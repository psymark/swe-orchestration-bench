---

## Additions by the benchmark

These points complete the roadmap above. Where the two differ, follow this section.

**Target 1**

- `LinkPredCoverage.update` also accepts a `pred_index_mat` with more than `k` columns. Only the first `k` columns count.
- The `popularity` tensor of `LinkPredAveragePopularity` can also hold integers. The result is a floating-point mean either way.

**Target 2**

- With a value tensor, `requires_grad` of a `HashTensor` is that of its value tensor.

**Target 4**

- `_find_parent` initializes any node it reaches that has no entry in `_parents`, not only the node it is called with. With `_parents == {1: 0}`, `_find_parent(1)` returns `0`.
