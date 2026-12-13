"""Best-effort filtering for historical text before prompting or storage."""
import re

_CREDENTIAL = re.compile(
    r"""(?ix)
    \b(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{12,}
    | \bbearer\s+[a-z0-9._~+/-]+=*
    | (?:\b(?:password|passwd|api[_ -]?key|(?:access[_ -]?)?token|secret)\b|密码|密钥|验证码)
      ["']?[ \t]*(?:[:=：]|是|为|[ \t])[ \t]*
      (?:"[^"\n]+"|'[^'\n]+'|[^\s，。；、,;]+)
    """
)


def redact_credentials(text: str) -> str:
    """Best-effort filtering for diary prompts and persisted prose."""
    return _CREDENTIAL.sub("[redacted]", text)
