### unhunk: does a test notice each hunk?

**3 hunks: 2 unproven, 1 covered, 0 inconclusive**

#### Unproven: the tests pass without these

- #2 `shop/cart.py:7-8`: `tests still pass`

  ```diff
  +    if weight > 20:
  +        return 9
  ```

- #3 `shop/export.py (new file)`: `tests still pass`

  ```diff
  +def to_csv(rows):
  +    return "\n".join(",".join(map(str, row)) for row in rows)
  ```

<details>
<summary>Covered (1)</summary>

- #1 `shop/cart.py:1-2`: `tests fail (exit code 1)`

</details>

<details>
<summary>Skipped (2)</summary>

- `shop/cart.py:5`: only comments or layout
- `tests/test_cart.py`: matches a skip glob

</details>

Command: `python -m pytest -q  (no shell)`. Range: `4fb46e898f..5d207884fa`.
