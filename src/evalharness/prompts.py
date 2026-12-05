"""Prompt construction and code extraction.

The template is versioned. Changing the wording changes what is being measured, so bump
PROMPT_TEMPLATE_VERSION whenever you edit it. Every run record stores the version and the full
prompt text.
"""

from __future__ import annotations

import re

from .tasks import Task

PROMPT_TEMPLATE_VERSION = "1"
# The "complete" template (HumanEval style) is versioned separately, so adding it did not change
# what earlier runs on the original tasks measured.
COMPLETE_TEMPLATE_VERSION = "1"

_TEMPLATE = """\
Write a Python 3.12 function that solves the problem below.

Problem: {title}

{description}

Use exactly this signature:

    {signature}

Use only the Python standard library. Do not read input or print output.
Reply with a single ```python code block containing the complete solution.
"""

_COMPLETE_TEMPLATE = """\
Complete the Python 3.12 function `{entry_point}` below. Keep its signature.

```python
{code}
```

Use only the Python standard library. Do not read input or print output.
Reply with a single ```python code block containing the complete function, with any imports and
helper functions it needs.
"""

_FENCE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def prompt_template_id(task: Task) -> str:
    """The template and version a task's prompt came from, stored on every sample."""
    if task.prompt_style == "complete":
        return f"complete-{COMPLETE_TEMPLATE_VERSION}"
    return f"spec-{PROMPT_TEMPLATE_VERSION}"


def build_prompt(task: Task) -> str:
    if task.prompt_style == "complete":
        return _COMPLETE_TEMPLATE.format(
            entry_point=task.entry_point, code=task.description.strip("\n")
        )
    return _TEMPLATE.format(
        title=task.title, description=task.description, signature=task.signature
    )


def extract_code(completion: str) -> str:
    """Return the first fenced code block, or the whole completion if there are no fences.

    Taking the first block is a deliberate, simple rule. Models sometimes put tests or examples
    in later blocks, and joining every block would mix those into the solution.
    """
    m = _FENCE.search(completion)
    return (m.group(1) if m else completion).strip() + "\n"
