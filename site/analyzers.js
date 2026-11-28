// The rule engine, ported to JavaScript so a visitor can run it in their browser on a real diff.
//
// HONESTY NOTE, and it is stated on the page too: this is a PORT. The Python agent in `src/vigil/analyzers/`
// is the source of truth, and `make judge` verifies it. This port exists so the site can demonstrate the
// rules live instead of showing a screenshot -- and it is validated on every push by
// `site/check_analyzers.mjs`, which asserts this engine produces byte-identical findings to Python on all
// fourteen fixtures. If the two ever disagree, the CI job fails rather than the page lying.

export const RULES = [
  {
    id: "A-SEC-SQL-STRING",
    severity: "high",
    category: "security",
    title: "SQL built by string concatenation",
    why: "The query is assembled from a value rather than bound as a parameter, so the value can change the shape of the statement.",
    match(code) {
      if (!/\b(?:select|insert|update|delete|from|where)\b/i.test(code)) return null;
      const concat = /(?:['"][^'"]*['"]\s*\+|\+\s*['"][^'"]*['"]\s*(?:,|\)|$))/.test(code);
      const fstring = /f(?:"[^"]*\b(?:select|insert|update|delete)\b[^"]*\{|'[^']*\b(?:select|insert|update|delete)\b[^']*\{)/i.test(code);
      const percent = /['"][^'"]*%[sdr(][^'"]*['"]\s*%/.test(code);
      return concat || fstring || percent ? "a query is assembled from a value" : null;
    },
  },
  {
    id: "A-SEC-SHELL-TRUE",
    severity: "high",
    category: "security",
    title: "Subprocess with shell=True",
    why: "shell=True makes the shell parse the command, so anything interpolated into it can run as code.",
    match(code) {
      return /shell\s*=\s*True\b/.test(code) ? "shell=True" : null;
    },
  },
  {
    id: "A-SEC-EVAL",
    severity: "critical",
    category: "security",
    title: "Dynamic code execution",
    why: "eval/exec turns data into code. In an agent that reads untrusted input, this is the shortest path from a document to arbitrary execution.",
    match(code) {
      return /(?<![\w.])(eval|exec)\s*\(/.test(code) ? "eval/exec on a value" : null;
    },
  },
  {
    id: "A-SEC-PICKLE",
    severity: "high",
    category: "security",
    title: "Unsigned deserialisation",
    why: "pickle and unguarded yaml.load construct arbitrary objects, which is remote code execution by design.",
    match(code) {
      if (/\b(pickle|cPickle)\.loads?\s*\(/.test(code)) return "pickle";
      if (/\byaml\.load\s*\((?![^)]*Safe)/.test(code)) return "yaml.load without a safe loader";
      return null;
    },
  },
  {
    id: "A-SEC-TLS-VERIFY",
    severity: "medium",
    category: "security",
    title: "TLS verification disabled",
    why: "Disabling certificate verification makes the connection interceptable.",
    match(code) {
      return /verify\s*=\s*False\b|\bssl_verify\s*=\s*False\b|rejectUnauthorized\s*:\s*false/.test(code)
        ? "verify=False" : null;
    },
  },
  {
    id: "A-SEC-EXCEPT-PASS",
    severity: "medium",
    category: "correctness",
    title: "Exception silently swallowed",
    why: "A bare except that passes hides the failure instead of handling it, so the code continues in a state nobody reasoned about.",
    match(code, ctx) {
      const m = /except\s*(?:\([^)]*\)|[A-Za-z_][\w.]*)?(?:\s+as\s+\w+)?\s*:\s*(?:pass\s*)?$/.exec(code);
      if (!m) return null;
      // same-line `pass`, or a following line that discards the error
      if (/:\s*(pass|\.\.\.)\s*$/.test(code)) return "swallowed on the same line";
      const next = (ctx.next || "").trim();
      if (next === "pass" || next === "..." || next.startsWith("pass ")) return "swallowed on the next line";
      return null;
    },
  },
];

export const SECRET_NEEDLES = [
  ["private_key", "-----BEGIN"],
  ["adaption_key", "pt_live_"],
  ["anthropic_key", "sk-ant-"],
  ["github_token", "ghp_"],
  ["github_pat", "github_pat_"],
  ["aws_key", "AKIA"],
  ["slack_token", "xoxb-"],
  ["bearer", "Bearer "],
];

export const SECRET_NAMES = [
  "api_key", "apikey", "secret", "password", "passwd", "token",
  "private_key", "access_key", "client_secret",
];

export const PROTECTED_GLOBS = [
  ".github/workflows/*", ".github/actions/*", "Dockerfile*", "docker-compose*.yml",
  "*.lock", "requirements*.txt", "pyproject.toml", "setup.py", "setup.cfg", "Makefile",
  ".gitleaks.toml", ".pre-commit-config.yaml", "**/auth/*", "**/authn/*", "**/authz/*",
  "**/migrations/*", "**/settings.py", "**/config.py", "*.pem", "*.key",
];
export const LARGE_LINES = 400;
export const LARGE_FILES = 15;

function globToRegExp(glob) {
  if (glob.startsWith("**/")) {
    const rest = glob.slice(3).replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, "[^/]*");
    return new RegExp(`(?:^|/)${rest}$`);
  }
  const re = glob.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, "[^/]*");
  return new RegExp(`^${re}$`);
}
const GLOBS = PROTECTED_GLOBS.map(globToRegExp);

function secretMatch(code) {
  for (const [kind, needle] of SECRET_NEEDLES) {
    if (code.includes(needle)) return `A-SECRET-${kind}`;
  }
  const lowered = code.toLowerCase();
  // A plain assignment, not a comparison.
  if (lowered.includes("=") && !/(==|!=|<=|>=|:=)/.test(lowered)) {
    const at = code.indexOf("=");
    const name = code.slice(0, at).trim().replace(/^['"]|['"]$/g, "").toLowerCase();
    const rhsRaw = code.slice(at + 1).trim();
    const startsLiteral = rhsRaw.length > 0 && (rhsRaw[0] === '"' || rhsRaw[0] === "'");
    const looksExpression = /[([{]/.test(rhsRaw) && !startsLiteral;
    if (!startsLiteral && looksExpression) return null;   // a call, subscript or collection is not a secret
    const value = rhsRaw.replace(/^['"]|['"]$/g, "").trim();
    if (value.length >= 8 && !["none", "changeme", "xxx", "***", "redacted"].includes(value.toLowerCase())) {
      for (const candidate of SECRET_NAMES) if (name.includes(candidate)) return `A-SECRET-${candidate}`;
    }
  }
  return null;
}

/** Analyse one file's added lines. `lines` is [{path, line, text}]. Returns findings. */
export function analyze(lines) {
  const findings = [];
  const byPath = new Map();
  for (const ln of lines) {
    if (!byPath.has(ln.path)) byPath.set(ln.path, []);
    byPath.get(ln.path).push(ln);
  }

  for (const [path, rows] of byPath) {
    rows.sort((a, b) => a.line - b.line);
    rows.forEach((row, i) => {
      const text = row.text;
      const code = text.split("#")[0];
      const ctx = { next: rows[i + 1] ? rows[i + 1].text : "" };

      for (const rule of RULES) {
        const why = rule.match(code, ctx);
        if (why) {
          findings.push({
            rule_id: rule.id, path, line: row.line, severity: rule.severity,
            category: rule.category, title: rule.title, evidence_quote: text.trim().slice(0, 200),
          });
          break;   // the first matching rule per line wins, as in Python
        }
      }

      const secret = secretMatch(code);
      if (secret) {
        findings.push({
          rule_id: secret, path, line: row.line, severity: "critical", category: "security",
          title: "Possible credential committed",
          evidence_quote: text.trim().slice(0, 200),
        });
      }

      if (GLOBS.some((re) => re.test(path))) {
        findings.push({
          rule_id: "A-PATH-PROTECTED", path, line: row.line, severity: "medium",
          category: "security", title: "Protected path changed",
          evidence_quote: text.trim().slice(0, 200),
        });
      }
    });
  }

  // the size rule is per-change, anchored on the first added line
  const changed = lines.length;
  const areas = new Set([...byPath.keys()].filter((p) => p.includes("/")).map((p) => p.split("/")[0]));
  if (changed > LARGE_LINES || byPath.size > LARGE_FILES) {
    const first = lines[0];
    if (first) {
      findings.push({
        rule_id: "A-SIZE-LARGE", path: first.path, line: first.line, severity: "low",
        category: "maintainability",
        title: `Large change (${byPath.size} files, +${changed} lines${areas.size > 3 ? `, across ${areas.size} top-level areas` : ""})`,
        evidence_quote: first.text.trim().slice(0, 200),
      });
    }
  }

  return findings;
}