"""
Dickson Engine V2 — Python Bignum Port

Ported from core/src/dickson.c (V2) + core/src/poly_alg.c

V2 is the general multi-dimensional engine:
    - Factorizes X^n - 1 over Z_{p^e} for arbitrary m
    - Uses polynomial Hensel lifting (Jacobian-Free Algebraic Lift)
    - Extracts traces via Newton-Girard recurrence on lifted polynomial
"""

import time
import sys
import os

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from poly_arith import (
    poly_add, poly_sub, poly_mul, poly_scalar_mul,
    poly_divmod, poly_mod, poly_ext_gcd, poly_mod_inverse, poly_mod_pow,
    poly_trim, poly_degree, int_mod_inverse,
    format_poly, format_factorization,
)


# --- Precomputed Seeds (Oxygen Tank) ---
# m=2 seeds: G(x) = x^2 + c*x + 1 (for n=p+1)
# m=3 seeds: G(x) = x^3 + c2*x^2 + c1*x + c0 (for n=p^2+p+1)
PRECOMPUTED_SEEDS = {
    # m=2 (n = p+1)
    (3, 2): [1, 0, 1],
    (5, 2): [1, 4, 1],
    (7, 2): [1, 4, 1],
    (11, 2): [1, 5, 1],
    (13, 2): [1, 7, 1],
    (101, 2): [1, 69, 1],
    (30011, 2): [1, 24064, 1],
    # m=3 (n = p^2+p+1)
    (2, 3): [1, 0, 1, 1],
    (3, 3): [2, 0, 1, 1],
    (5, 3): [4, 0, 4, 1],
    (7, 3): [6, 0, 3, 1],
    (11, 3): [10, 4, 0, 1],
    (13, 3): [12, 0, 3, 1],
    (17, 3): [16, 2, 1, 1],
    (19, 3): [18, 4, 17, 1],
    (23, 3): [22, 13, 20, 1],
    (29, 3): [28, 20, 19, 1],
    (31, 3): [30, 24, 24, 1],
    (37, 3): [36, 34, 19, 1],
    (41, 3): [40, 23, 28, 1],
    (47, 3): [46, 25, 17, 1],
    (53, 3): [52, 51, 30, 1],
    (59, 3): [58, 6, 54, 1],
    (61, 3): [60, 18, 45, 1],
    (67, 3): [66, 8, 18, 1],
    (71, 3): [70, 4, 65, 1],
    (79, 3): [78, 17, 37, 1],
    (83, 3): [82, 2, 6, 1],
    (89, 3): [88, 67, 41, 1],
    (97, 3): [96, 12, 83, 1],
    (101, 3): [100, 88, 84, 1],
    (107, 3): [106, 11, 99, 1],
    (113, 3): [112, 77, 16, 1],
    (127, 3): [126, 120, 87, 1],
    (131, 3): [130, 124, 48, 1],
    (137, 3): [136, 76, 115, 1],
    (139, 3): [138, 106, 99, 1],
    (149, 3): [148, 87, 117, 1],
    (151, 3): [150, 51, 7, 1],
    (157, 3): [156, 62, 70, 1],
    (163, 3): [162, 12, 112, 1],
    (167, 3): [166, 139, 71, 1],
    (173, 3): [172, 4, 7, 1],
    (179, 3): [178, 49, 0, 1],
    (181, 3): [180, 176, 53, 1],
    (191, 3): [190, 143, 75, 1],
    (193, 3): [192, 115, 32, 1],
    (197, 3): [196, 158, 186, 1],
    (199, 3): [198, 161, 166, 1],
}


def get_precomputed_seed(p, m, n_val=None):
    """
    Look up precomputed seed polynomial for (p, m).

    Precomputed entries are primitive seeds for the canonical families
    n = p + 1 (m = 2) and n = p^2 + p + 1 (m = 3). When n_val is given,
    return None unless n_val matches that canonical family.
    """
    if n_val is not None:
        if m == 2 and n_val != p + 1:
            return None
        if m == 3 and n_val != p * p + p + 1:
            return None
    return PRECOMPUTED_SEEDS.get((p, m))


def dickson_v2_algebraic_lift(p, e, m, G_base, n_val):
    """
    Jacobian-Free Algebraic Seed Lifting.

    Lifts polynomial G(x) from mod p to mod p^e using the formula:
        E(x) = [X^n - 1 mod G_h(x)] / p^h  (mod p)
        ΔG(x) = E(x) · H⁻¹(x) mod G₁(x)   (over F_p)
        G_{h+1}(x) = G_h(x) + p^h · ΔG(x)

    Key optimization: H⁻¹(x) is computed ONCE and reused at every step.
    """
    G_lifted = list(G_base)
    current_mod = p

    if e <= 1:
        return G_lifted

    # --- PRE-COMPUTATION: H_inv Caching ---
    # Construct X^n - 1 and divide by G_base over F_p to get H_1(x)
    Xn_minus_1 = [0] * (n_val + 1)
    Xn_minus_1[n_val] = 1
    Xn_minus_1[0] = (-1) % p

    H_1, R_0 = poly_divmod(Xn_minus_1, G_base, p)

    # Compute the universally reusable inverse H_inv(x) mod G_1(x) over F_p
    H_inv = poly_mod_inverse(H_1, G_base, p)
    if H_inv is None:
        raise ValueError("H_1(x) is not invertible mod G_1(x) — lift failed")

    # X polynomial for fast modular exponentiation
    X_poly = [0, 1]

    # --- FAST LIFTING LOOP ---
    for h in range(1, e):
        next_mod = current_mod * p

        # 1. Fast Remainder: X^n mod G_h(x) over Z_{p^{h+1}}
        Xn_mod = poly_mod_pow(X_poly, n_val, G_lifted, next_mod)
        # R_h = X^n - 1 mod G_h(x)
        R_h = list(Xn_mod)
        R_h[0] = (R_h[0] - 1) % next_mod

        # 2. Extract E(x) = R_h(x) / p^h mod p
        E = [0] * len(R_h)
        for i in range(len(R_h)):
            raw_val = R_h[i] % next_mod
            if raw_val < 0:
                raw_val += next_mod
            e_val = (raw_val // current_mod) % p
            E[i] = e_val % p
        E = poly_trim(E)

        # 3. Compute ΔG(x) = E(x) · H_inv(x) mod G_1(x) over F_p
        E_mul_Hinv = poly_mul(E, H_inv, p)
        Delta_G = poly_mod(E_mul_Hinv, G_base, p)

        # 4. Construct G_{h+1}(x) = G_h(x) + p^h · ΔG(x) mod p^{h+1}
        for i in range(len(Delta_G)):
            if i < len(G_lifted):
                delta_val = Delta_G[i] % p
                scaled_delta = (delta_val * current_mod) % next_mod
                G_lifted[i] = (G_lifted[i] + scaled_delta) % next_mod

        current_mod = next_mod

    return poly_trim(G_lifted)


def dickson_v2_multidimensional_dispatch(p, e, m, G_lifted, total_target_traces):
    """
    Multi-dimensional Dickson Generator Array (Newton-Girard recurrence).

    Extracts traces T_k from the lifted polynomial G(x) using:
        T_k = Σ_{j=1}^{m} (-1)^{j-1} · A_j · T_{k-j}

    where A_j are the symmetric parameters extracted from G(x).
    """
    final_mod = p ** e

    # Extract symmetric parameters A_j from G_lifted
    # G(x) = x^m + c_{m-1}·x^{m-1} + ... + c_0
    # A_j = (-1)^j · c_{m-j}
    A = [0] * (m + 1)
    for j in range(1, m + 1):
        idx = m - j
        coeff = G_lifted[idx] if idx < len(G_lifted) else 0
        sign = -1 if (j % 2 != 0) else 1
        A[j] = (coeff * sign) % final_mod

    # Allocate trace array
    max_T = max(total_target_traces, m)
    T = [0] * (max_T + 1)

    # Initial traces
    T[0] = m
    if total_target_traces >= 1:
        T[1] = A[1]

    # Newton-Girard initialization (k = 2..m)
    for k in range(2, min(m, total_target_traces) + 1):
        param_sum = 0
        for j in range(1, k):
            term = (A[j] * T[k - j]) % final_mod
            sign = 1 if (j % 2 != 0) else -1
            param_sum = (param_sum + sign * term) % final_mod
        tail = (k * A[k]) % final_mod
        tail_sign = 1 if (k % 2 != 0) else -1
        T[k] = (param_sum + tail_sign * tail) % final_mod

    # Main recurrence (k > m)
    for k in range(m + 1, total_target_traces + 1):
        next_T = 0
        for j in range(1, m + 1):
            term = (A[j] * T[k - j]) % final_mod
            sign = 1 if (j % 2 != 0) else -1
            next_T = (next_T + sign * term) % final_mod
        T[k] = next_T

    return T


def _solve_linear_system_mod_pe(matrix, p, mod):
    """
    Solve an m x m_s linear system M * c = b over Z_{p^e} given as an
    augmented matrix of shape m x (m_s + 1), assuming the m_s columns of M
    are linearly independent modulo p.

    Returns the solution list [c_0, ..., c_{m_s - 1}] modulo mod.
    """
    rows = len(matrix)
    m_s = len(matrix[0]) - 1
    A = [[val % mod for val in row] for row in matrix]

    for col in range(m_s):
        pivot = None
        for r in range(col, rows):
            if A[r][col] % p != 0:
                pivot = r
                break
        if pivot is None:
            raise ValueError(
                f"Singular linear system modulo p={p} at column {col} "
                f"(seed polynomial may not be primitive/irreducible)"
            )
        if pivot != col:
            A[col], A[pivot] = A[pivot], A[col]

        piv_inv = pow(A[col][col], -1, mod)
        piv_row = A[col]
        for j in range(col, m_s + 1):
            piv_row[j] = (piv_row[j] * piv_inv) % mod

        for r in range(rows):
            if r == col:
                continue
            factor = A[r][col]
            if factor == 0:
                continue
            row_r = A[r]
            for j in range(col, m_s + 1):
                row_r[j] = (row_r[j] - factor * piv_row[j]) % mod

    for r in range(m_s, rows):
        if A[r][m_s] % mod != 0:
            raise ValueError("Inconsistent linear system over Z_{p^e} in fallback track")

    return [A[col][m_s] % mod for col in range(m_s)]


def _reconstruct_coset_fallback(coset_rep, m_coset, m, G_lifted, p, final_mod):
    """
    Fallback track: recover the minimal polynomial of beta = X^{coset_rep}
    in the quotient ring Z_{p^e}[X] / <G_lifted(X)> via unit-pivot Gaussian
    elimination over Z_{p^e}.

    Used unconditionally whenever p <= m_coset or p | (m // m_coset).
    """
    beta = poly_mod_pow([0, 1], coset_rep, G_lifted, final_mod)

    # Powers: 1, beta, beta^2, ..., beta^{m_coset} mod G_lifted
    powers = [[1]]
    for _ in range(1, m_coset + 1):
        nxt = poly_mod(poly_mul(powers[-1], beta, final_mod), G_lifted, final_mod)
        powers.append(nxt)

    # Augmented matrix M * c = -beta^{m_coset} mod final_mod (size m x (m_coset + 1))
    matrix = [[0] * (m_coset + 1) for _ in range(m)]
    for c in range(m_coset):
        pc = powers[c]
        for r in range(min(m, len(pc))):
            matrix[r][c] = pc[r] % final_mod
    top = powers[m_coset]
    for r in range(min(m, len(top))):
        matrix[r][m_coset] = (-top[r]) % final_mod

    sol = _solve_linear_system_mod_pe(matrix, p, final_mod)
    return sol + [1]


def dickson_v2_reconstruct_factors(p, e, m, T, n_val, G_lifted=None):
    """
    Reconstruct all irreducible factors of X^n - 1 over Z_{p^e} from the
    global trace array T via dual-track sub-coset dispatch.

    Algorithm:
      1. Partition Z_n into p-cyclotomic cosets.
      2. For each nonzero coset {i, ip, ip^2, ...} of size m_coset:
         - Primary track (p > m_coset and p does not divide m // m_coset):
           scale traces by (m // m_coset)^{-1} mod p^e and invert via
           Newton-Girard identities.
         - Fallback track (p <= m_coset or p divides m // m_coset):
           recover the minimal polynomial of X^i mod G_lifted(X) over Z_{p^e}
           via unit-pivot Gaussian elimination.

    Returns list of monic factor polynomials as coefficient lists.
    """
    final_mod = p ** e
    factors = []

    # (x - 1) corresponds to index 0
    factors.append([(final_mod - 1) % final_mod, 1])

    visited = [False] * n_val
    visited[0] = True

    for i in range(1, n_val):
        if visited[i]:
            continue

        # Trace the p-cyclotomic coset
        m_coset = 0
        curr = i
        while not visited[curr]:
            visited[curr] = True
            curr = (curr * p) % n_val
            m_coset += 1

        # Dual-track sub-coset trace dispatch:
        # Primary track requires BOTH p > m_coset AND p \nmid (m // m_coset).
        scale = m // m_coset
        if p > m_coset and scale % p != 0:
            scale_inv = pow(scale, -1, final_mod)

            med_traces = [0] * (m_coset + 1)
            for k in range(1, m_coset + 1):
                idx = (i * k) % n_val
                raw_trace = (m % final_mod) if idx == 0 else T[idx]
                med_traces[k] = (raw_trace * scale_inv) % final_mod

            # Newton-Girard: traces -> elementary symmetric polynomials
            e_sym = [0] * (m_coset + 1)
            e_sym[0] = 1
            for k in range(1, m_coset + 1):
                sum_val = 0
                for j in range(1, k + 1):
                    term = (e_sym[k - j] * med_traces[j]) % final_mod
                    if (j - 1) % 2 != 0:
                        term = (-term) % final_mod
                    sum_val = (sum_val + term) % final_mod
                k_inv = pow(k, -1, final_mod)
                e_sym[k] = (sum_val * k_inv) % final_mod

            # f(x) = x^{m_coset} + sum_{k=1}^{m_coset} (-1)^k * e_sym[k] * x^{m_coset - k}
            factor_coeffs = [0] * (m_coset + 1)
            factor_coeffs[m_coset] = 1
            for k in range(1, m_coset + 1):
                sign = -1 if (k % 2 != 0) else 1
                factor_coeffs[m_coset - k] = (sign * e_sym[k]) % final_mod

            factors.append(factor_coeffs)
        else:
            if G_lifted is None:
                raise ValueError(
                    f"G_lifted is required for fallback reconstruction "
                    f"(p={p}, m={m}, m_coset={m_coset}, scale={scale})"
                )
            factors.append(
                _reconstruct_coset_fallback(i, m_coset, m, G_lifted, p, final_mod)
            )

    return factors


def dickson_v2_full_pipeline(p, e, G_base, n_val):
    """
    Run the complete V2 pipeline (end-to-end, matching SageMath's scope):
        1. Algebraic Lift: G_base (mod p) → G_lifted (mod p^e)
        2. Multidimensional Dispatch: extract n traces from G_lifted
        3. Factor Reconstruction: MED + Newton-Girard

    Returns (elapsed_time, factors).
    factors = list of coefficient lists [[a0, a1, ...], ...]
    Timer covers all three stages (seed already provided).
    """
    start = time.time()

    # Stage 1: Algebraic Lift
    m = len(G_base) - 1
    G_lifted = dickson_v2_algebraic_lift(p, e, m, G_base, n_val)

    # Stage 2: Trace Generation
    T = dickson_v2_multidimensional_dispatch(p, e, m, G_lifted, n_val)

    # Stage 3: Factor Reconstruction (dual-track)
    factors = dickson_v2_reconstruct_factors(p, e, m, T, n_val, G_lifted=G_lifted)

    elapsed = time.time() - start
    return elapsed, factors


# --- Auto-Seeder ---

def dickson_v2_find_primitive_seed(p, n_val):
    """
    Find a primitive seed polynomial G(x) over F_p.
    Computes m = ord_n(p) internally.
    Uses random search with integrity checks (O(log n) verification).
    """
    if n_val == 1:
        return [(-1) % p, 1]

    m = 1
    curr = p % n_val
    while curr != 1 and m <= n_val:
        curr = (curr * p) % n_val
        m += 1
    if m > n_val:
        raise RuntimeError(f"Could not compute m for p={p}, n={n_val}")

    import random

    # Prime factorization of n_val
    factors = []
    temp = n_val
    d = 2
    while d * d <= temp:
        if temp % d == 0:
            factors.append(d)
            while temp % d == 0:
                temp //= d
        d += 1
    if temp > 1:
        factors.append(temp)

    X = [0, 1]

    for attempt in range(200000):
        # Generate random monic polynomial of degree m
        G = [0] * (m + 1)
        G[m] = 1  # monic
        G[0] = 1 + random.randint(0, p - 2)  # nonzero constant term
        for i in range(1, m):
            G[i] = random.randint(0, p - 1)

        # Check: X^n ≡ 1 mod G(x) over F_p
        res_n = poly_mod_pow(X, n_val, G, p)
        if not (poly_degree(res_n) == 0 and res_n[0] == 1):
            continue

        # Short-cycle & irreducibility defense:
        # gcd(X^{n/q} - 1 mod G, G) == 1 for all prime factors q of n guarantees
        # every root of G has exact order n, so deg(G) = ord_n(p) forces G irreducible.
        is_primitive = True
        for q in factors:
            sub_order = n_val // q
            res_sub = poly_mod_pow(X, sub_order, G, p)
            res_sub[0] = (res_sub[0] - 1) % p
            res_sub = poly_trim(res_sub)
            g_poly, _, _ = poly_ext_gcd(res_sub, G, p)
            if poly_degree(poly_trim(g_poly)) > 0:
                is_primitive = False
                break

        if is_primitive:
            return G

    raise RuntimeError(f"Could not find primitive seed for p={p}, m={m}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python3 dickson_v2.py <p> <e> [n]")
        sys.exit(1)

    p = int(sys.argv[1])
    e = int(sys.argv[2])
    n = int(sys.argv[3]) if len(sys.argv) >= 4 else p + 1

    # Compute m = multiplicative order of p mod n
    m = 1
    curr = p % n
    while curr != 1 and m < n:
        curr = (curr * (p % n)) % n
        m += 1

    # Get seed (verify n matches precomputed canonical family)
    seed = get_precomputed_seed(p, m, n_val=n)
    if seed is None:
        print(f"No precomputed seed for p={p}, m={m}. Auto-searching...")
        seed = dickson_v2_find_primitive_seed(p, n)

    elapsed, factors = dickson_v2_full_pipeline(p, e, seed, n)
    print(f"Time Elapsed  : {elapsed:.6f}")
    print(f"Factor Count  : {len(factors)}")
    print(f"Factorization : {format_factorization(factors, p**e)}")
