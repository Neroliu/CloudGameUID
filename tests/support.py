"""Load CloudGameUID modules in isolation without starting gsuid_core."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def stub_module(name: str, **attributes) -> ModuleType:
    module = ModuleType(name)
    module.__dict__.update(attributes)
    return module


class DummyLogger:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def exception(self, *args, **kwargs):
        pass


class DummyMessageSegment:
    @staticmethod
    def at(user_id: str):
        return {"type": "at", "data": str(user_id)}

    @staticmethod
    def text(content: str):
        return {"type": "text", "data": content}

    @staticmethod
    def image(data):
        return {"type": "image", "data": data}

    @staticmethod
    def node(content_list):
        return {"type": "node", "data": list(content_list)}


def load_modules(relative_paths: list[str], stubs: dict[str, ModuleType] | None = None) -> dict[str, ModuleType]:
    """Load one or more repo modules with package hierarchy & gsuid_core stubs."""
    modules: dict[str, ModuleType] = dict(stubs or {})
    modules.setdefault("gsuid_core.logger", stub_module("gsuid_core.logger", logger=DummyLogger()))
    modules.setdefault(
        "gsuid_core.segment",
        stub_module("gsuid_core.segment", MessageSegment=DummyMessageSegment),
    )
    modules.setdefault(
        "gsuid_core.data_store",
        stub_module(
            "gsuid_core.data_store",
            get_res_path=lambda _name: Path(tempfile.gettempdir()) / "cgm_test_res",
        ),
    )

    for imported in list(modules):
        components = imported.split(".")
        for index in range(1, len(components)):
            package = ".".join(components[:index])
            if package not in modules and package not in sys.modules:
                mod = stub_module(package)
                mod.__path__ = []
                modules[package] = mod

    loaded: dict[str, ModuleType] = {}
    with patch.dict(sys.modules, modules):
        for rel in relative_paths:
            path = ROOT / rel
            parts = Path(rel).with_suffix("").parts
            if parts[-1] == "__init__":
                name = ".".join(parts[:-1])
                is_pkg = True
            else:
                name = ".".join(parts)
                is_pkg = False

            for index in range(1, len(parts)):
                package = ".".join(parts[:index])
                if package not in sys.modules:
                    mod = stub_module(package)
                    mod.__path__ = [str(ROOT.joinpath(*parts[:index]))]
                    sys.modules[package] = mod

            spec = importlib.util.spec_from_file_location(name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            if is_pkg:
                module.__path__ = [str(path.parent)]
            sys.modules[name] = module
            spec.loader.exec_module(module)
            loaded[rel] = module
    return loaded


# ── Shared Node.js DOM harness for template / console JS behaviour tests ──

# The inline scripts under test (``user_task_config.html`` / ``views/console/app.js``) rely on
# real DOM APIs. This harness implements the subset they use instead of one-off stubs per test:
# element creation/traversal, attributes/classes/dataset, selector matching and the document
# lookups. All Node-based tests build on the same definitions so a newly used DOM API only has
# to be added in one place.
NODE_DOM_HARNESS = r"""
const vm = require('vm');

function matchesSimple(el, part) {
  if (!el || typeof el !== 'object' || typeof el.tagName !== 'string') return false;
  const tagMatch = part.match(/^([a-zA-Z][\w-]*)/);
  if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
  for (const m of part.matchAll(/#([\w-]+)/g)) if (el.id !== m[1]) return false;
  for (const m of part.matchAll(/\.([\w-]+)/g)) if (!el.classList || !el.classList.contains(m[1])) return false;
  for (const m of part.matchAll(/\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]/g)) {
    const value = el.getAttribute ? el.getAttribute(m[1]) : null;
    if (m[2] !== undefined) {
      if (value !== m[2]) return false;
    } else if (value === null || value === undefined || value === '') {
      return false;
    }
  }
  return true;
}

function matchesSelector(el, selector) {
  const raw = String(selector || '').trim();
  if (!raw) return false;
  return raw.split(',').some((chunk) => {
    const parts = chunk.trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return false;
    if (!matchesSimple(el, parts[parts.length - 1])) return false;
    let idx = parts.length - 2;
    let node = el.parentNode;
    while (node && idx >= 0) {
      if (matchesSimple(node, parts[idx])) idx -= 1;
      node = node.parentNode;
    }
    return idx < 0;
  });
}

function walkNodes(node, visit) {
  if (!node || typeof node !== 'object') return;
  visit(node);
  if (Array.isArray(node.children)) node.children.forEach((c) => walkNodes(c, visit));
}

function queryAll(root, selector) {
  const out = [];
  walkNodes(root, (node) => {
    if (node !== root && typeof node.tagName === 'string' && node.tagName !== '#TEXT' && matchesSelector(node, selector)) {
      out.push(node);
    }
  });
  return out;
}

class Elem {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.style = {};
    this.dataset = {};
    this.attributes = {};
    this._classes = new Set();
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.type = '';
    this.placeholder = '';
    this.title = '';
    this.id = '';
    this.href = '';
    this.src = '';
    this.onclick = null;
    this.onchange = null;
    this.oninput = null;
    this.onkeydown = null;
    this._listeners = new Map();
    this._removed = false;
    if (this.tagName === 'TEMPLATE') this.content = new Elem('fragment');
    const self = this;
    this.classList = {
      add(...cs) { cs.forEach((c) => { if (c) self._classes.add(String(c)); }); },
      remove(...cs) { cs.forEach((c) => self._classes.delete(String(c))); },
      toggle(c, f) {
        const name = String(c);
        if (f === undefined) {
          if (self._classes.has(name)) self._classes.delete(name); else self._classes.add(name);
        } else if (f) self._classes.add(name); else self._classes.delete(name);
        return self._classes.has(name);
      },
      contains(c) { return self._classes.has(String(c)); },
      item(i) { return Array.from(self._classes)[i] ?? null; },
    };
  }
  get className() { return Array.from(this._classes).join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get textContent() { return this._textContent; }
  set textContent(v) {
    this._textContent = String(v ?? '');
    this.children.forEach((c) => { if (c && typeof c === 'object') c.parentNode = null; });
    this.children = [];
  }
  get innerHTML() { return this._textContent; }
  set innerHTML(v) { this.textContent = v; }
  get firstChild() { return this.children[0] ?? null; }
  get lastChild() { return this.children[this.children.length - 1] ?? null; }
  get parentElement() { return this.parentNode; }
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  get selectedIndex() { return this.options.findIndex((o) => o.value === this.value); }
  set selectedIndex(i) { const opt = this.options[Number(i)]; if (opt) this.value = opt.value; }
  appendChild(c) {
    if (!c) return c;
    if (c.parentNode && c.parentNode !== this && Array.isArray(c.parentNode.children)) {
      c.parentNode.children = c.parentNode.children.filter((x) => x !== c);
    }
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  append(...cs) { cs.forEach((c) => this.appendChild(c)); }
  insertBefore(c, ref) {
    if (!c) return c;
    const idx = ref ? this.children.indexOf(ref) : -1;
    c.parentNode = this;
    if (idx >= 0) this.children.splice(idx, 0, c); else this.children.push(c);
    return c;
  }
  removeChild(c) {
    const i = this.children.indexOf(c);
    if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; }
    return c;
  }
  replaceChildren(...cs) {
    this.children.forEach((c) => { if (c && typeof c === 'object') c.parentNode = null; });
    this.children = [];
    this.append(...cs);
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); this._removed = true; }
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const arr = this._listeners.get(type) || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }
  dispatchEvent(type, ev) {
    const event = ev || { type, target: this, preventDefault() {}, stopPropagation() {} };
    (this._listeners.get(type) || []).forEach((fn) => fn(event));
  }
  focus() { document.activeElement = this; }
  blur() { if (document.activeElement === this) document.activeElement = null; }
  scrollIntoView() { this._scrolled = true; }
  setAttribute(name, value) {
    const key = String(name);
    if (key === 'id') this.id = String(value);
    else if (key === 'class') this.className = String(value);
    else {
      this.attributes[key] = String(value);
      if (key.startsWith('data-')) {
        const prop = key.slice(5).replace(/-([a-z])/g, (_m, ch) => ch.toUpperCase());
        this.dataset[prop] = String(value);
      }
    }
  }
  getAttribute(name) {
    const key = String(name);
    if (key === 'id') return this.id || null;
    if (key === 'class') return this.className || null;
    return Object.prototype.hasOwnProperty.call(this.attributes, key) ? this.attributes[key] : null;
  }
  removeAttribute(name) {
    const key = String(name);
    if (key === 'id') this.id = '';
    else if (key === 'class') this.className = '';
    else delete this.attributes[key];
  }
  matches(selector) { return matchesSelector(this, selector); }
  closest(selector) {
    let node = this;
    while (node) {
      if (node.tagName && matchesSelector(node, selector)) return node;
      node = node.parentNode;
    }
    return null;
  }
  querySelector(selector) { return queryAll(this, selector)[0] || null; }
  querySelectorAll(selector) { return queryAll(this, selector); }
}

function collectAllText(node, out = []) {
  if (!node) return out;
  if (node.textContent) out.push(String(node.textContent));
  if (node.value !== undefined && node.value !== '') out.push(String(node.value));
  if (Array.isArray(node.children)) node.children.forEach((c) => collectAllText(c, out));
  return out;
}

function findAll(root, pred, out = []) {
  if (!root) return out;
  if (pred(root)) out.push(root);
  if (Array.isArray(root.children)) root.children.forEach((c) => findAll(c, pred, out));
  return out;
}

const elemsById = new Map();
const body = new Elem('body');
const head = new Elem('head');
const documentElement = new Elem('html');
const document = {
  title: '',
  hidden: false,
  body,
  head,
  documentElement,
  activeElement: null,
  fullscreenElement: null,
  createElement: (tag) => new Elem(tag),
  createElementNS: (_ns, tag) => new Elem(tag),
  createTextNode: (txt) => ({ nodeType: 3, tagName: '#TEXT', textContent: String(txt), parentNode: null, children: [] }),
  createDocumentFragment: () => new Elem('fragment'),
  importNode: (node) => node,
  getElementById: (id) => {
    const key = String(id);
    if (!elemsById.has(key)) {
      const el = new Elem('div');
      el.id = key;
      elemsById.set(key, el);
      el.parentNode = body;
      body.children.push(el);
    }
    return elemsById.get(key);
  },
  querySelector: (selector) => {
    const sel = String(selector || '').trim();
    const single = sel.match(/^#([\w-]+)$/);
    if (single) return document.getElementById(single[1]);
    const found = queryAll(body, sel);
    if (found.length) return found[0];
    for (const el of elemsById.values()) {
      if (matchesSelector(el, sel)) return el;
    }
    return null;
  },
  querySelectorAll: (selector) => {
    const sel = String(selector || '').trim();
    const found = queryAll(body, sel);
    const single = sel.match(/^#([\w-]+)$/);
    if (single) {
      const el = document.getElementById(single[1]);
      if (!found.includes(el)) found.push(el);
      return found;
    }
    for (const el of elemsById.values()) {
      if (!found.includes(el) && matchesSelector(el, sel)) found.push(el);
    }
    return found;
  },
  addEventListener: () => {},
  removeEventListener: () => {},
  exitFullscreen: async () => {},
  _elemsById: elemsById,
  _seed: (id, tag) => {
    const el = new Elem(tag || 'div');
    el.id = String(id);
    elemsById.set(String(id), el);
    el.parentNode = body;
    if (!body.children.includes(el)) body.children.push(el);
    return el;
  },
};
documentElement.appendChild(head);
"""


def build_node_dom_harness(prefix: str = "") -> str:
    """Return the shared DOM harness JS, optionally preceded by a test-specific preamble."""
    return prefix + NODE_DOM_HARNESS


async def run_node_script(code: str) -> tuple[int, str, str]:
    """Run JavaScript through Node's stdin and return (returncode, stdout, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        "node",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate(code.encode("utf-8"))
    return (
        int(proc.returncode or 0),
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
    )

