"""CUDA kernels of the lattice Boltzmann adapter, compiled at run time with NVRTC (shipped with the
CUDA build of PyTorch: no compiler, no download) and launched through the CUDA driver API on
PyTorch's own stream and memory. Two kernels per time step:
- stream: pull of the 19 populations from the neighbours, half-way bounce-back on solid cells;
- collide: regularized BGK + Smagorinsky, optional accumulation of rho and u for time averages.
Layout: structure of arrays f[i * N + n], cells numbered x-major (n = (x * ny + y) * nz + z).
Flags: 0 solid (bounce-back), 1 fluid, 2 mirrored ghost (read as a neighbour, never updated here).
"""
from __future__ import annotations

import ctypes
import glob
import os
from pathlib import Path

_SRC = r"""
extern "C" {
__constant__ int CX[19] = {0, 1,-1, 0, 0, 0, 0, 1,-1, 1,-1, 1,-1, 1,-1, 0, 0, 0, 0};
__constant__ int CY[19] = {0, 0, 0, 1,-1, 0, 0, 1,-1,-1, 1, 0, 0, 0, 0, 1,-1, 1,-1};
__constant__ int CZ[19] = {0, 0, 0, 0, 0, 1,-1, 0, 0, 0, 0, 1,-1,-1, 1, 1,-1,-1, 1};
__constant__ int OP[19] = {0, 2, 1, 4, 3, 6, 5, 8, 7,10, 9,12,11,14,13,16,15,18,17};

__global__ void lbm_stream(const float* __restrict__ fp, float* __restrict__ f,
                           const unsigned char* __restrict__ flag, long long N, long long sx, long long sy)
{
    long long n = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (n >= N || flag[n] != 1) return;
    f[n] = fp[n];
#pragma unroll
    for (int i = 1; i < 19; i++) {
        long long s = n - (CX[i] * sx + CY[i] * sy + CZ[i]);
        f[(long long)i * N + n] = (flag[s] == 0) ? fp[(long long)OP[i] * N + n] : fp[(long long)i * N + s];
    }
}

__global__ void lbm_collide(const float* __restrict__ f, float* __restrict__ fp,
                            const unsigned char* __restrict__ flag, long long N, float tau0, float cs2,
                            int acc, float* __restrict__ rsum, float* __restrict__ usum)
{
    long long n = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (n >= N || flag[n] != 1) return;
    float g[19];
    float rho = 0.f, mx = 0.f, my = 0.f, mz = 0.f;
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float v = f[(long long)i * N + n];
        g[i] = v; rho += v; mx += CX[i] * v; my += CY[i] * v; mz += CZ[i] * v;
    }
    float ux = mx / rho, uy = my / rho, uz = mz / rho;
    float usq = ux * ux + uy * uy + uz * uz;
    float pxx = 0.f, pyy = 0.f, pzz = 0.f, pxy = 0.f, pxz = 0.f, pyz = 0.f;
    float fe[19];
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float w = (i == 0) ? (1.f / 3.f) : ((i < 7) ? (1.f / 18.f) : (1.f / 36.f));
        float cu = CX[i] * ux + CY[i] * uy + CZ[i] * uz;
        float e = w * rho * (1.f + 3.f * cu + 4.5f * cu * cu - 1.5f * usq);
        fe[i] = e;
        float d = g[i] - e;
        pxx += CX[i] * CX[i] * d; pyy += CY[i] * CY[i] * d; pzz += CZ[i] * CZ[i] * d;
        pxy += CX[i] * CY[i] * d; pxz += CX[i] * CZ[i] * d; pyz += CY[i] * CZ[i] * d;
    }
    float tau = tau0;
    if (cs2 > 0.f) {
        float nrm = sqrtf(pxx * pxx + pyy * pyy + pzz * pzz + 2.f * (pxy * pxy + pxz * pxz + pyz * pyz));
        tau = 0.5f * (tau0 + sqrtf(tau0 * tau0 + cs2 * nrm / rho));
    }
    float om = 1.f - 1.f / tau;
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float w = (i == 0) ? (1.f / 3.f) : ((i < 7) ? (1.f / 18.f) : (1.f / 36.f));
        float qxx = CX[i] * CX[i] - 1.f / 3.f, qyy = CY[i] * CY[i] - 1.f / 3.f, qzz = CZ[i] * CZ[i] - 1.f / 3.f;
        float neq = 4.5f * w * (qxx * pxx + qyy * pyy + qzz * pzz
                                + 2.f * (CX[i] * CY[i] * pxy + CX[i] * CZ[i] * pxz + CY[i] * CZ[i] * pyz));
        fp[(long long)i * N + n] = fe[i] + om * neq;
    }
    if (acc) {
        rsum[n] += rho; usum[n] += ux; usum[N + n] += uy; usum[2 * N + n] += uz;
    }
}

// open boundaries: non-equilibrium extrapolation from the inner neighbour (Guo et al. 2002)
// kind 0: velocity (ub imposed, rho from the inner cell); kind 1: pressure (rho_b imposed, u from the inner cell)
__global__ void lbm_bc(float* __restrict__ f, const long long* __restrict__ cells, const long long* __restrict__ inner,
                       long long M, long long N, int kind, float rho_b, float ubx, float uby, float ubz)
{
    long long k = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= M) return;
    long long c = cells[k], q = inner[k];
    float g[19];
    float rho = 0.f, mx = 0.f, my = 0.f, mz = 0.f;
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float v = f[(long long)i * N + q];
        g[i] = v; rho += v; mx += CX[i] * v; my += CY[i] * v; mz += CZ[i] * v;
    }
    float ux = mx / rho, uy = my / rho, uz = mz / rho;
    float rb = (kind == 0) ? rho : rho_b;
    float vx = (kind == 0) ? ubx : ux, vy = (kind == 0) ? uby : uy, vz = (kind == 0) ? ubz : uz;
    float usq = ux * ux + uy * uy + uz * uz, vsq = vx * vx + vy * vy + vz * vz;
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float w = (i == 0) ? (1.f / 3.f) : ((i < 7) ? (1.f / 18.f) : (1.f / 36.f));
        float cu = CX[i] * ux + CY[i] * uy + CZ[i] * uz;
        float cv = CX[i] * vx + CY[i] * vy + CZ[i] * vz;
        float ei = w * rho * (1.f + 3.f * cu + 4.5f * cu * cu - 1.5f * usq);
        float eb = w * rb * (1.f + 3.f * cv + 4.5f * cv * cv - 1.5f * vsq);
        f[(long long)i * N + c] = eb + (g[i] - ei);
    }
}
}
"""

_FUSED = r"""
// ---- one pass per time step: pull streaming + bounce-back + open boundaries + collision --------------
// Populations are stored as (f - w_i) * SCALE: in 16 bits (IEEE half, the "FP16 S" storage of FluidX3D)
// or in 32 bits; every computation is in 32-bit floats. A holds the post-collision state of step t, B gets
// step t+1. Flags: 0 solid, 1 fluid, 2 mirrored ghost (read only), 3 open-boundary cell (bcid -> row: its
// boundary brow[] and its inner offset binner[]; on an edge or a corner of the box the inner cell is the
// diagonal one, inside every open face it touches, so it is never another boundary cell).
__device__ __forceinline__ unsigned short f2h(float f) { unsigned short h; asm("cvt.rn.f16.f32 %0, %1;" : "=h"(h) : "f"(f)); return h; }
__device__ __forceinline__ float h2f(unsigned short h) { float f; asm("cvt.f32.f16 %0, %1;" : "=f"(f) : "h"(h)); return f; }
__device__ __forceinline__ float wq(int i) { return (i == 0) ? (1.f / 3.f) : ((i < 7) ? (1.f / 18.f) : (1.f / 36.f)); }
#define SCALE 1024.f
__device__ __forceinline__ float ld(const unsigned short v) { return h2f(v) * (1.f / SCALE); }
__device__ __forceinline__ float ld(const float v) { return v; }
__device__ __forceinline__ void st(unsigned short* p, float x) { *p = f2h(x * SCALE); }
__device__ __forceinline__ void st(float* p, float x) { *p = x; }

template <typename T>
__device__ __forceinline__ void gather(const T* __restrict__ A, const unsigned char* __restrict__ flag,
                                       long long n, long long N, long long sx, long long sy, float* g)
{
#pragma unroll
    for (int i = 0; i < 19; i++) {
        long long s = n - (CX[i] * sx + CY[i] * sy + CZ[i]);
        g[i] = ((i > 0 && flag[s] == 0) ? ld(A[(long long)OP[i] * N + n]) : ld(A[(long long)i * N + s])) + wq(i);
    }
}

template <typename T>
__device__ void fused(const T* __restrict__ A, T* __restrict__ B, const unsigned char* __restrict__ flag,
                      const int* __restrict__ bcid, long long N, long long sx, long long sy, float tau0,
                      float cs2, int acc, float* __restrict__ rsum, float* __restrict__ usum,
                      const int* __restrict__ bkind, const float* __restrict__ brho,
                      const float* __restrict__ bu, const long long* __restrict__ binner,
                      const int* __restrict__ brow)
{
    long long n = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (n >= N) return;
    unsigned char fl = flag[n];
    if (fl != 1 && fl != 3) return;
    float g[19];
    gather(A, flag, n, N, sx, sy, g);
    if (fl == 3) {                 // open boundary: non-equilibrium extrapolation from the inner neighbour
        int row = bcid[n], b = brow[row];      // row: this cell (its own inner offset), b: its boundary
        float h[19];
        gather(A, flag, n + binner[row], N, sx, sy, h);
        float r = 0.f, mx = 0.f, my = 0.f, mz = 0.f;
        for (int i = 0; i < 19; i++) { r += h[i]; mx += CX[i] * h[i]; my += CY[i] * h[i]; mz += CZ[i] * h[i]; }
        float ux = mx / r, uy = my / r, uz = mz / r, usq = ux * ux + uy * uy + uz * uz;
        int k = bkind[b];
        // kind 0 velocity (rho from inside), 1 pressure (u from inside), 2 both imposed (edge of a velocity
        // face and a pressure face: the sequential path ended with that state there)
        float rb = (k == 0) ? r : brho[b];
        float vx = (k != 1) ? bu[3 * b] : ux, vy = (k != 1) ? bu[3 * b + 1] : uy, vz = (k != 1) ? bu[3 * b + 2] : uz;
        float vsq = vx * vx + vy * vy + vz * vz;
        for (int i = 0; i < 19; i++) {
            float cu = CX[i] * ux + CY[i] * uy + CZ[i] * uz, cv = CX[i] * vx + CY[i] * vy + CZ[i] * vz;
            g[i] = wq(i) * rb * (1.f + 3.f * cv + 4.5f * cv * cv - 1.5f * vsq)
                 + h[i] - wq(i) * r * (1.f + 3.f * cu + 4.5f * cu * cu - 1.5f * usq);
        }
    }
    float rho = 0.f, mx = 0.f, my = 0.f, mz = 0.f;
#pragma unroll
    for (int i = 0; i < 19; i++) { rho += g[i]; mx += CX[i] * g[i]; my += CY[i] * g[i]; mz += CZ[i] * g[i]; }
    float ux = mx / rho, uy = my / rho, uz = mz / rho, usq = ux * ux + uy * uy + uz * uz;
    float pxx = 0.f, pyy = 0.f, pzz = 0.f, pxy = 0.f, pxz = 0.f, pyz = 0.f, fe[19];
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float cu = CX[i] * ux + CY[i] * uy + CZ[i] * uz;
        float e = wq(i) * rho * (1.f + 3.f * cu + 4.5f * cu * cu - 1.5f * usq);
        fe[i] = e;
        float d = g[i] - e;
        pxx += CX[i] * CX[i] * d; pyy += CY[i] * CY[i] * d; pzz += CZ[i] * CZ[i] * d;
        pxy += CX[i] * CY[i] * d; pxz += CX[i] * CZ[i] * d; pyz += CY[i] * CZ[i] * d;
    }
    float tau = tau0;
    if (cs2 > 0.f) {
        float nrm = sqrtf(pxx * pxx + pyy * pyy + pzz * pzz + 2.f * (pxy * pxy + pxz * pxz + pyz * pyz));
        tau = 0.5f * (tau0 + sqrtf(tau0 * tau0 + cs2 * nrm / rho));
    }
    float om = 1.f - 1.f / tau;
#pragma unroll
    for (int i = 0; i < 19; i++) {
        float qxx = CX[i] * CX[i] - 1.f / 3.f, qyy = CY[i] * CY[i] - 1.f / 3.f, qzz = CZ[i] * CZ[i] - 1.f / 3.f;
        float neq = 4.5f * wq(i) * (qxx * pxx + qyy * pyy + qzz * pzz
                    + 2.f * (CX[i] * CY[i] * pxy + CX[i] * CZ[i] * pxz + CY[i] * CZ[i] * pyz));
        st(&B[(long long)i * N + n], fe[i] + om * neq - wq(i));
    }
    if (acc) { rsum[n] += rho; usum[n] += ux; usum[N + n] += uy; usum[2 * N + n] += uz; }
}

extern "C" __global__ void lbm_fused16(const unsigned short* A, unsigned short* B, const unsigned char* flag, const int* bcid,
    long long N, long long sx, long long sy, float tau0, float cs2, int acc, float* rsum, float* usum,
    const int* bkind, const float* brho, const float* bu, const long long* binner, const int* brow)
{ fused<unsigned short>(A, B, flag, bcid, N, sx, sy, tau0, cs2, acc, rsum, usum, bkind, brho, bu, binner, brow); }

extern "C" __global__ void lbm_fused32(const float* A, float* B, const unsigned char* flag, const int* bcid,
    long long N, long long sx, long long sy, float tau0, float cs2, int acc, float* rsum, float* usum,
    const int* bkind, const float* brho, const float* bu, const long long* binner, const int* brow)
{ fused<float>(A, B, flag, bcid, N, sx, sy, tau0, cs2, acc, rsum, usum, bkind, brho, bu, binner, brow); }
"""


def _nvrtc():
    import torch
    import sys
    for lib in (Path(torch.__file__).parent / "lib", Path(sys.prefix) / "Library" / "bin", Path(sys.prefix) / "lib"):
        c = sorted(glob.glob(str(lib / "nvrtc64_*.dll"))) + sorted(glob.glob(str(lib / "libnvrtc.so*")))
        c = [p for p in c if "builtins" not in p and ".alt." not in p]
        if c:
            if os.name == "nt":
                os.add_dll_directory(str(lib))
                # NVRTC loads nvrtc-builtins by bare name at compile time (error 7 without it); preloading it
                # here makes that lookup find the module already in the process, without touching PATH
                for b in sorted(glob.glob(str(lib / "nvrtc-builtins64_*.dll"))):
                    ctypes.CDLL(b)
            return ctypes.CDLL(c[0])
    raise RuntimeError("NVRTC not found in the environment (CUDA build of PyTorch)")


class Kernels:
    def __init__(self):
        import torch
        torch.cuda.init()
        torch.zeros(1, device="cuda")                      # makes PyTorch's primary context current
        self.cu = ctypes.WinDLL("nvcuda.dll") if os.name == "nt" else ctypes.CDLL("libcuda.so.1")
        nv = _nvrtc()
        prog = ctypes.c_void_p()
        self._ok(nv.nvrtcCreateProgram(ctypes.byref(prog), (_SRC + _FUSED).encode(), b"lbm.cu", 0, None, None), "create", nv)
        major, minor = torch.cuda.get_device_capability()
        ptx = None
        for arch in (f"compute_{major}{minor}", "compute_90", "compute_80"):
            opts = [f"--gpu-architecture={arch}".encode(), b"--use_fast_math", b"-default-device"]
            arr = (ctypes.c_char_p * len(opts))(*opts)
            rc = nv.nvrtcCompileProgram(prog, len(opts), arr)
            if rc != 0:
                ls = ctypes.c_size_t()
                nv.nvrtcGetProgramLogSize(prog, ctypes.byref(ls))
                lb = ctypes.create_string_buffer(ls.value)
                nv.nvrtcGetProgramLog(prog, lb)
                self.log = f"{arch}: rc {rc} {lb.value.decode(errors='replace')[:600]}"
            if rc == 0:
                size = ctypes.c_size_t()
                nv.nvrtcGetPTXSize(prog, ctypes.byref(size))
                buf = ctypes.create_string_buffer(size.value)
                nv.nvrtcGetPTX(prog, buf)
                ptx, self.arch = buf.raw, arch
                break
        nv.nvrtcDestroyProgram(ctypes.byref(prog))
        if ptx is None:
            raise RuntimeError("NVRTC could not compile the LBM kernels: " + getattr(self, "log", ""))
        self.mod = ctypes.c_void_p()
        self._cu(self.cu.cuModuleLoadData(ctypes.byref(self.mod), ptx), "module")
        self.k = {}
        for name in ("lbm_stream", "lbm_collide", "lbm_bc", "lbm_fused16", "lbm_fused32"):
            fn = ctypes.c_void_p()
            self._cu(self.cu.cuModuleGetFunction(ctypes.byref(fn), self.mod, name.encode()), name)
            self.k[name] = fn

    @staticmethod
    def _ok(code, what, nv):
        if code != 0:
            raise RuntimeError(f"NVRTC {what} failed ({code})")

    @staticmethod
    def _cu(code, what):
        if code != 0:
            raise RuntimeError(f"CUDA driver {what} failed ({code})")

    def launch(self, name, n, args):
        import torch
        keep = []
        ptrs = []
        for a in args:
            if isinstance(a, torch.Tensor):
                v = ctypes.c_void_p(a.data_ptr())
            elif isinstance(a, float):
                v = ctypes.c_float(a)
            elif isinstance(a, tuple) and a[0] == "ll":
                v = ctypes.c_longlong(a[1])
            else:
                v = ctypes.c_int(int(a))
            keep.append(v)
            ptrs.append(ctypes.cast(ctypes.pointer(v), ctypes.c_void_p))
        params = (ctypes.c_void_p * len(ptrs))(*ptrs)
        bs = 256
        grid = (n + bs - 1) // bs
        stream = ctypes.c_void_p(torch.cuda.current_stream().cuda_stream)
        self._cu(self.cu.cuLaunchKernel(self.k[name], grid, 1, 1, bs, 1, 1, 0, stream, params, None), name)
