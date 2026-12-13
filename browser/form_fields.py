"""Form field discovery.

Walks a live page and returns a :class:`FormField` for every input the agent
might have to fill, with the best label we can find for it.

Label resolution, in order of reliability:

1. ``aria-label`` / ``aria-labelledby``
2. a ``<label for=...>`` pointing at the element
3. an ancestor ``<label>`` wrapping it
4. the nearest preceding heading/legend/text node
5. ``placeholder``, then ``name``

We use ``get_by_label`` / ``get_by_role`` locators where possible rather than
brittle CSS paths, and never screen coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

from core.logging_setup import get_logger

log = get_logger(__name__)

#: Fields we discover but never touch automatically.
SKIP_TYPES = {"hidden", "submit", "button", "image", "reset"}

#: Field names that indicate a file upload target.
RESUME_FIELD_HINTS = ["resume", "cv", "curriculum"]
COVER_LETTER_FIELD_HINTS = ["cover", "letter", "motivation"]


@dataclass
class FormField:
    """One fillable control on an application form."""

    index: int
    tag: str                    # input | select | textarea
    field_type: str             # text | email | select | radio | checkbox | file | textarea ...
    label: str
    name: str = ""
    element_id: str = ""
    placeholder: str = ""
    required: bool = False
    options: List[str] = field(default_factory=list)
    current_value: str = ""
    selector: str = ""

    @property
    def is_file_upload(self) -> bool:
        return self.field_type == "file"

    @property
    def is_choice(self) -> bool:
        return self.field_type in {"select", "radio", "checkbox"}

    @property
    def question_text(self) -> str:
        """Best available human-readable prompt for this field."""
        return self.label or self.placeholder or self.name or f"field #{self.index}"

    def wants_resume(self) -> bool:
        blob = f"{self.label} {self.name} {self.element_id}".lower()
        return self.is_file_upload and any(h in blob for h in RESUME_FIELD_HINTS)

    def wants_cover_letter(self) -> bool:
        blob = f"{self.label} {self.name} {self.element_id}".lower()
        return any(h in blob for h in COVER_LETTER_FIELD_HINTS)

    def __str__(self) -> str:  # pragma: no cover - display only
        req = " *" if self.required else ""
        opts = f" [{', '.join(self.options[:4])}]" if self.options else ""
        return f"<{self.field_type}>{req} {self.question_text}{opts}"


# JavaScript run in the page to enumerate controls with their resolved labels.
# Doing this in one evaluate() call is dramatically faster than round-tripping
# per element, and lets us read the label the way a screen reader would.
_DISCOVERY_JS = r"""
() => {
  const SKIP = new Set(['hidden','submit','button','image','reset']);

  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const labelFor = (el) => {
    // 0. For a radio/checkbox group the question is the group's legend, not the
    //    option's own label ("Yes"/"No"), so check the fieldset first.
    const type0 = (el.tagName.toLowerCase() === 'input' ? (el.type || '') : '').toLowerCase();
    if (type0 === 'radio') {
      const fs = el.closest('fieldset');
      if (fs) {
        const legend = fs.querySelector('legend');
        if (legend && legend.innerText.trim()) return legend.innerText.trim();
      }
      const grouped = el.closest('[role="radiogroup"], [class*="question"]');
      if (grouped) {
        const gl = grouped.getAttribute('aria-label')
          || (grouped.querySelector('legend, .label, [class*="label"]') || {}).innerText;
        if (gl && gl.trim()) return gl.trim();
      }
    }

    // 1. aria-label
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();

    // 2. aria-labelledby
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const parts = labelledBy.split(/\s+/)
        .map(id => document.getElementById(id))
        .filter(Boolean)
        .map(n => n.innerText.trim());
      if (parts.length) return parts.join(' ').trim();
    }

    // 3. <label for="id">
    if (el.id) {
      const escaped = (window.CSS && CSS.escape) ? CSS.escape(el.id) : el.id;
      const lbl = document.querySelector(`label[for="${escaped}"]`);
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }

    // 4. wrapping <label>
    const wrapper = el.closest('label');
    if (wrapper && wrapper.innerText.trim()) return wrapper.innerText.trim();

    // 5. nearest preceding legend / heading / labelled container
    const container = el.closest('fieldset, .field, .form-group, [class*="question"], [class*="field"], div');
    if (container) {
      const legend = container.querySelector('legend, .label, [class*="label"], h1, h2, h3, h4, h5, h6');
      if (legend && legend.innerText.trim() && legend.innerText.trim().length < 300) {
        return legend.innerText.trim();
      }
    }

    // 6. placeholder / name
    return (el.getAttribute('placeholder') || el.getAttribute('name') || '').trim();
  };

  const results = [];
  const nodes = document.querySelectorAll('input, select, textarea');

  nodes.forEach((el, i) => {
    const tag = el.tagName.toLowerCase();
    let type = (tag === 'input' ? (el.type || 'text') : tag).toLowerCase();
    if (SKIP.has(type)) return;
    if (!visible(el) && type !== 'file') return;   // file inputs are often visually hidden

    let options = [];
    if (tag === 'select') {
      options = Array.from(el.options)
        .map(o => (o.label || o.text || o.value || '').trim())
        .filter(v => v && !/^(select|choose|--|please select)/i.test(v));
    } else if (type === 'radio' && el.name) {
      const escaped = (window.CSS && CSS.escape) ? CSS.escape(el.name) : el.name;
      options = Array.from(document.querySelectorAll(`input[type="radio"][name="${escaped}"]`))
        .map(r => {
          const rl = r.id ? document.querySelector(`label[for="${(window.CSS&&CSS.escape)?CSS.escape(r.id):r.id}"]`) : null;
          return (rl ? rl.innerText.trim() : (r.value || '')).trim();
        })
        .filter(Boolean);
    }

    // Deduplicate radio groups: keep only the first member.
    if (type === 'radio' && el.name) {
      const first = document.querySelector(`input[type="radio"][name="${(window.CSS&&CSS.escape)?CSS.escape(el.name):el.name}"]`);
      if (first !== el) return;
    }

    let selector = '';
    if (el.id) {
      selector = `#${(window.CSS && CSS.escape) ? CSS.escape(el.id) : el.id}`;
    } else if (el.name) {
      selector = `${tag}[name="${el.name.replace(/"/g, '\\"')}"]`;
    } else {
      selector = `${tag}:nth-of-type(${i + 1})`;
    }

    results.push({
      index: i,
      tag,
      field_type: type,
      label: labelFor(el).slice(0, 400),
      name: el.getAttribute('name') || '',
      element_id: el.id || '',
      placeholder: el.getAttribute('placeholder') || '',
      required: el.required || el.getAttribute('aria-required') === 'true'
                || /\*/.test(labelFor(el)),
      options: options.slice(0, 40),
      current_value: (type === 'checkbox' || type === 'radio')
        ? String(el.checked) : String(el.value || ''),
      selector,
    });
  });

  return results;
}
"""


async def discover_fields(page: Any) -> List[FormField]:
    """Enumerate every fillable control on the current page."""
    try:
        raw: List[Dict[str, Any]] = await page.evaluate(_DISCOVERY_JS)
    except Exception as exc:  # noqa: BLE001 - a broken page must not crash the run
        log.error("Field discovery failed: %s", exc)
        return []

    fields: List[FormField] = []
    for item in raw:
        label = _clean_label(item.get("label", ""))
        fields.append(
            FormField(
                index=int(item.get("index", 0)),
                tag=item.get("tag", ""),
                field_type=item.get("field_type", "text"),
                label=label,
                name=item.get("name", ""),
                element_id=item.get("element_id", ""),
                placeholder=item.get("placeholder", ""),
                required=bool(item.get("required")),
                options=[str(o) for o in item.get("options", [])],
                current_value=str(item.get("current_value", "")),
                selector=item.get("selector", ""),
            )
        )
    log.info("Discovered %d fillable fields", len(fields))
    return fields


def _clean_label(label: str) -> str:
    """Tidy a scraped label: drop the required marker and collapse whitespace."""
    import re

    text = re.sub(r"\s+", " ", (label or "")).strip()
    text = re.sub(r"\s*\*\s*$", "", text)
    text = re.sub(r"\s*\(required\)\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*\(optional\)\s*$", "", text, flags=re.IGNORECASE)
    return text.strip()


def find_submit_button_selectors() -> List[str]:
    """Selectors that plausibly point at a final-submit control.

    Ordered most-specific first. The caller must still confirm the visible text
    before clicking - see ``PlaywrightWorker.find_submit_button``.
    """
    return [
        "button[type='submit']",
        "input[type='submit']",
        "button:has-text('Submit Application')",
        "button:has-text('Submit application')",
        "button:has-text('Submit')",
        "button:has-text('Send Application')",
        "button:has-text('Apply')",
        "[role='button']:has-text('Submit')",
        "a:has-text('Submit Application')",
    ]


#: Text that must NOT be treated as a final submit (these advance a wizard).
NON_FINAL_BUTTON_TEXT = [
    "next", "continue", "save and continue", "review", "back", "previous",
    "save draft", "add", "upload",
]
