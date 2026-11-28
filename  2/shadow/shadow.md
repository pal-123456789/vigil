# Shadow run — nothing was written

The review below was composed and validated exactly as in a real run. The forge was replaced with one that records instead of writing, so no comment, review or commit left this machine.

## What would have been written

| action | target | detail |
|---|---|---|
| `create_pending_review` | fake/fx03#3 | 3 comment(s) |
| `submit_review` | SHADOW_0 | body 637 chars |

## The review body

```markdown
## Vigil review · run `r_86d12953dd4174b8`

**3 finding(s):** 1 critical, 1 high, 1 low

- 🛑 critical **SQL injection via string concatenation of user input** — `src/app/users.py:12`
- ⚠️ high **SQL built by string concatenation** — `src/app/users.py:12`
- ℹ️ low **is_admin raises AttributeError on None or non-dict user** — `src/app/users.py:17`

### What was not checked
- **verify**: the sandbox was unavailable, so the tests were NOT run
- Cost of this run: $0.0000

<sub>Vigil reviews and never merges. Every decision is in the sealed trace for this run; `vigil audit verify` checks it.</sub>

<!-- vigil:run=r_86d12953dd4174b8 -->
```

## The 3 inline comment(s)

### `src/app/users.py:12`

```markdown
**🛑 critical** · SQL injection via string concatenation of user input

The email parameter is concatenated directly into the SQL string, so any value containing a single quote (e.g., x' OR '1'='1) alters the query, enabling authentication bypass or data exfiltration. The added comment on line 11 explicitly acknowledges the practice is unsafe, and the adjacent get_user() already demonstrates the correct parameterized pattern that should be used here.

```
    sql = "SELECT * FROM users WHERE email = '" + email + "'"
```

<sub>rule `L-MODEL` · confidence 0.99</sub>
```

### `src/app/users.py:12`

```markdown
**⚠️ high** · SQL built by string concatenation

The query is assembled from a value rather than bound as a parameter, so the value can change the shape of the statement. Use a parameterised query instead.

```
sql = "SELECT * FROM users WHERE email = '" + email + "'"
```

<sub>rule `A-SEC-SQL-STRING` · confidence 0.90</sub>
```

### `src/app/users.py:17`

```markdown
**ℹ️ low** · is_admin raises AttributeError on None or non-dict user

The function assumes user is a dict-like object. If callers pass None or a DB row/ORM object without a .get method, this line raises AttributeError instead of returning False. A guard (e.g., isinstance check or getattr(user, 'role', None)) or a documented type contract would make it safe.

```
    return user.get("role") == "admin"
```

<sub>rule `L-MODEL` · confidence 0.40</sub>
```
