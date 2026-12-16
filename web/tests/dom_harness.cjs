// Minimal socket-free DOM/timer test harness shared by frontend regression suites.
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tag = tag;
    this.nodeType = tag === '#text' ? 3 : 1;
    this.children = [];
    this.className = '';
    this.text = '';
    this.value = '';
    this.attributes = {};
    this.dataset = {};
    this.handlers = {};
    this.style = {};
    this.classList = {
      contains: name => this.className.split(' ').includes(name),
      toggle: (name, on) => {
        const classes = new Set(this.className.split(' ').filter(Boolean));
        if (on ?? !classes.has(name)) classes.add(name); else classes.delete(name);
        this.className = [...classes].join(' ');
      },
      add: name => this.classList.toggle(name, true),
      remove: name => this.classList.toggle(name, false),
    };
  }
  get childNodes() { return this.children; }
  get firstChild() { return this.children[0]; }
  set textContent(text) { this.text = String(text); this.children = []; }
  get textContent() { return this.text + this.children.map(n => n.textContent).join(' '); }
  appendChild(node) {
    node.parent = this;
    node.ownerDocument ||= this.ownerDocument;
    this.children.push(node);
    return node;
  }
  append(...nodes) {
    nodes.forEach(node => this.appendChild(node));
  }
  replaceChildren(...nodes) {
    const document = this.ownerDocument;
    if (document && this.children.some(child => descendants(child).includes(document.activeElement))) {
      document.activeElement = document.body;
    }
    this.children = [];
    this.text = '';
    nodes.forEach(node => this.appendChild(node));
  }
  remove() {
    if (!this.parent) return;
    const document = this.ownerDocument;
    if (document && descendants(this).includes(document.activeElement)) document.activeElement = document.body;
    this.parent.children = this.parent.children.filter(child => child !== this);
    this.parent = null;
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
  getClientRects() {
    for (let node = this; node; node = node.parent) {
      if (node.hidden || node.classList.contains('hidden-row') || node.classList.contains('collapsed')) return [];
    }
    return [{}];
  }
  focus(options) {
    if (this.inert || !this.getClientRects().length) return;
    this.ownerDocument.activeElement = this;
    this.focusOptions = options;
  }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  closest() {
    if (['button', 'a', 'input', 'textarea', 'select', 'label', 'form'].includes(this.tag) || this.attributes.role) return this;
    return this.parent?.closest() || null;
  }
  fire(name, props = {}) {
    const event = {
      target: this,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.propagationStopped = true; },
      ...props,
    };
    this.handlers[name]?.(event);
    return event;
  }
}

const descendants = node => [node, ...node.children.flatMap(descendants)];

function mockLegacyCopy(document, result = true) {
  const steps = [];
  const create = document.createElement;
  document.createElement = tag => {
    const element = create(tag);
    if (tag === 'textarea') {
      element.focus = options => {
        steps.push(['focus', options.preventScroll]);
        Element.prototype.focus.call(element, options);
      };
      element.select = () => steps.push(['select']);
      element.setSelectionRange = (start, end) => steps.push(['setSelectionRange', start, end]);
    }
    return element;
  };
  document.execCommand = command => {
    steps.push([command, document.activeElement]);
    return result;
  };
  return steps;
}

function harness() {
  const nodes = new Map();
  const timers = new Map();
  const intervals = new Map();
  let timerId = 0;
  const navigations = [];
  const window = {
    location: { search: '?task_id=t%201', assign: href => navigations.push(href) },
    getSelection: () => ({ toString: () => '' }),
    addEventListener(name, fn) { this[name] = fn; },
  };
  const document = {
    title: '',
    hidden: false,
    documentElement: new Element('html'),
    body: new Element('body'),
    getElementById: id => {
      if (!nodes.has(id)) nodes.set(id, document.createElement('div'));
      return nodes.get(id);
    },
    createElement: tag => Object.assign(new Element(tag), { ownerDocument: document }),
    createElementNS: (_ns, tag) => Object.assign(new Element(tag), { ownerDocument: document }),
    createTextNode: text => { const node = new Element('#text'); node.textContent = text; return node; },
    addEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  document.activeElement = document.body;
  const context = vm.createContext({
    window, document, URLSearchParams, HTMLElement: Element, Node: { TEXT_NODE: 3 },
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: (fn, ms) => { const id = ++timerId; timers.set(id, { fn, ms }); return id; },
    clearTimeout: id => timers.delete(id),
    setInterval: (fn, ms) => { const id = ++timerId; intervals.set(id, { fn, ms }); return id; },
    clearInterval: id => intervals.delete(id),
    fetch: () => { throw new Error('Unexpected fetch'); },
  });
  return { context, nodes, timers, intervals, window, document, navigations };
}

module.exports = { Element, descendants, harness, mockLegacyCopy };
