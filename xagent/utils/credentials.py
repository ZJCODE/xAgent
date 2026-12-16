"""Best-effort filtering for historical text before prompting or storage."""
import re

_CREDENTIAL = re.compile(
    r"""(?ix)
    \b(?:sk-|gh[pousr]_|github_pat_|pypi-|xox[baprs]-)[a-z0-9._-]{10,}
    | \bAKIA[0-9A-Z]{16}\b
    | \bbearer[ \t]+[a-z0-9._~+/-]{6,}=*
    | (?:\b(?:password|passwd|api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?|pypi[_ -]?)?token|secret)\b|密码|密钥|验证码)
      ["']?[ \t]*(?:[:=：]|是|为)[ \t]*
      (?:"[^"\n]+"|'[^'\n]+'|[a-z0-9._~+/=@!#$%^&*-]{4,})
    | (?:\b(?:password|passwd|api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?|pypi[_ -]?)?token|secret)\b|密码|密钥)
      [ \t]+
      (?:"[^"\n]{4,}"|'[^'\n]{4,}'|(?=[a-z0-9._~+/=-]*[\d._~+/=-])[a-z0-9._~+/=-]{8,}|[a-z0-9._~+/=-]{20,})
    | 验证码[ \t]+[0-9]{4,12}\b
    """
)


def redact_credentials(text: str) -> str:
    """Best-effort filtering for diary prompts and persisted prose."""
    return _CREDENTIAL.sub("[redacted]", text)
