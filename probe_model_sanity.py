"""Model sanity probe (plan §9 test 6): pooling/prefix guard.
Known-similar pairs must outscore known-different pairs — catches a wrong
pooling mode or a misplaced prefix, both of which degrade silently."""
import sys
import numpy as np

sys.path.insert(0, '.')
from archivr import analysis_models

FAILS = []
def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)

emb = analysis_models.Embedder("data")
print("model:", emb.name, "dim:", emb.dim)
check("dim is 768", emb.dim == 768, str(emb.dim))

pairs = {
    "same topic": ("Thousands marched against the war in Washington today",
                   "A huge antiwar march filled the streets of Washington"),
    "related":    ("Thousands marched against the war in Washington today",
                   "The city council meets every Tuesday afternoon"),
    "unrelated":  ("Thousands marched against the war in Washington today",
                   "Delicious recipe for chocolate chip cookies"),
}
texts = [t for p in pairs.values() for t in p]
V = emb.encode(texts)
check("output shape (6, 768)", V.shape == (6, 768), str(V.shape))
check("vectors L2-normalised",
      np.allclose(np.linalg.norm(V, axis=1), 1.0, atol=1e-3))

s = V @ V.T
sim_same = s[0][1]
sim_related = s[0][3]
sim_unrelated = s[0][5]
print(f"cos: same={sim_same:.3f} related={sim_related:.3f} unrelated={sim_unrelated:.3f}")
check("similar > related", sim_same > sim_related,
      f"{sim_same:.3f} vs {sim_related:.3f}")
check("similar > unrelated", sim_same > sim_unrelated,
      f"{sim_same:.3f} vs {sim_unrelated:.3f}")
check("self-similarity ~1", abs(s[0][0] - 1.0) < 1e-3)

# determinism
V2 = emb.encode(texts)
check("deterministic encoding", np.allclose(V, V2, atol=1e-5))

# long-caption window path doesn't crash and stays normalised
long_text = ("march march march " * 400) + " #FreePalestine"
v = emb.encode([long_text])
check("long caption handled", v.shape == (1, 768)
      and np.isclose(np.linalg.norm(v[0]), 1.0, atol=1e-3))

# empty string edge
v0 = emb.encode([""])
check("empty caption handled", v0.shape == (1, 768)
      and np.isfinite(v0).all())

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASSED")
