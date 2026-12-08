// Sanitizes the module summary HTML produced by the server (KAccess::dump_chain
// and dump_named_module ship get_display() output) before it reaches v-html.
//
// get_display() embeds administrator supplied configuration values verbatim
// (for example KRedirectMark::get_display writes the configured target), so the
// string is untrusted even though it comes from our own backend. The renderer is
// therefore allow-list based: unknown elements are dropped, event handler and
// unknown attributes are removed, and URL attributes must not resolve to an
// active scheme. It is not a general purpose HTML sanitizer; keep it small.

const ALLOWED_TAGS = new Set([
  'a', 'b', 'i', 'em', 'strong', 'span', 'div', 'br', 'font', 'small', 'sub',
  'sup', 'u', 'p', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tfoot', 'tr',
  'td', 'th', 'code', 'pre', 'hr', 'blockquote', 'dl', 'dt', 'dd', 's', 'strike',
])

const VOID_TAGS = new Set(['br', 'hr'])

// Elements whose whole subtree is removed, including their text.
const DROP_SUBTREE = new Set([
  'script', 'style', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet',
  'template', 'noscript', 'noembed', 'svg', 'math', 'form', 'input', 'select',
  'textarea', 'button', 'link', 'meta', 'base', 'title', 'head', 'audio',
  'video', 'source', 'track', 'canvas', 'map', 'area', 'dialog', 'slot',
])

// Elements that never have content: only the tag itself is removed.
const DROP_SELF = new Set([
  'input', 'link', 'meta', 'base', 'source', 'track', 'area', 'embed', 'frame',
  'param', 'col', 'wbr', 'keygen',
])

const GLOBAL_ATTRS = new Set(['class', 'id', 'title', 'lang', 'dir'])

const TAG_ATTRS: Record<string, Set<string>> = {
  a: new Set(['href', 'target', 'rel', 'name']),
  font: new Set(['color', 'size', 'face']),
  table: new Set(['border', 'cellpadding', 'cellspacing', 'width', 'summary']),
  td: new Set(['colspan', 'rowspan', 'align', 'valign', 'width', 'height', 'nowrap']),
  th: new Set(['colspan', 'rowspan', 'align', 'valign', 'width', 'height', 'scope', 'nowrap']),
  tr: new Set(['align', 'valign']),
  ol: new Set(['start', 'type']),
  ul: new Set(['type']),
  p: new Set(['align']),
  div: new Set(['align']),
  hr: new Set(['size', 'width']),
}

// Attributes whose value is a URL and must be scheme checked.
const URL_ATTRS = new Set(['href', 'src', 'action', 'formaction', 'xlink:href', 'poster', 'background'])

const TAG_PATTERN = /^<(\/?)([a-zA-Z][a-zA-Z0-9:_-]*)/

const NAMED_REFERENCES: Record<string, string> = { colon: ':', tab: '\t', newline: '\n', sol: '/', bsol: '\\' }

function decodeCharacterReferences(value: string): string {
  return value.replace(/&(?:#(\d{1,7})|#[xX]([0-9a-fA-F]{1,6})|([a-zA-Z]{2,10}));/g, (match, dec, hex, name) => {
    if (dec) {
      const code = Number.parseInt(dec, 10)
      return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : match
    }
    if (hex) {
      const code = Number.parseInt(hex, 16)
      return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : match
    }
    return NAMED_REFERENCES[String(name).toLowerCase()] ?? match
  })
}

function isActiveUrlValue(value: string): boolean {
  // Browsers ignore leading control characters and whitespace inside a scheme
  // and decode character references in attributes, so normalise both first.
  const decoded = decodeCharacterReferences(value)
  let normalised = ''
  for (const char of decoded) {
    if (char.codePointAt(0)! > 0x20) normalised += char
  }
  const scheme = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(normalised)
  if (!scheme) return false
  const name = scheme[1].toLowerCase()
  return name !== 'http' && name !== 'https' && name !== 'mailto' && name !== 'tel'
}

function escapeAttribute(value: string): string {
  // Existing character references are left alone so a second pass is stable;
  // quotes and angle brackets are escaped, which is enough to stay inside the
  // double quoted attribute we emit.
  return value.replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function escapeText(value: string): string {
  return value.replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

interface ParsedAttribute {
  name: string
  value: string
  hasValue: boolean
}

function parseAttributes(source: string): ParsedAttribute[] {
  const attributes: ParsedAttribute[] = []
  let index = 0
  while (index < source.length) {
    while (index < source.length && /\s/.test(source[index])) index++
    if (index >= source.length || source[index] === '/') break
    const nameStart = index
    while (index < source.length && !/[\s=/>]/.test(source[index])) index++
    const name = source.slice(nameStart, index)
    if (!name) {
      index++
      continue
    }
    while (index < source.length && /\s/.test(source[index])) index++
    if (source[index] !== '=') {
      attributes.push({ name, value: '', hasValue: false })
      continue
    }
    index++
    while (index < source.length && /\s/.test(source[index])) index++
    const quote = source[index]
    if (quote === '"' || quote === "'") {
      index++
      const valueStart = index
      while (index < source.length && source[index] !== quote) index++
      attributes.push({ name, value: source.slice(valueStart, index), hasValue: true })
      index++
    } else {
      const valueStart = index
      while (index < source.length && !/[\s>]/.test(source[index])) index++
      attributes.push({ name, value: source.slice(valueStart, index), hasValue: true })
    }
  }
  return attributes
}

// Returns the index just past the closing tag of a dropped subtree.
function skipSubtree(html: string, tagName: string, from: number): number {
  const pattern = new RegExp(`<(/?)${tagName}(?![a-zA-Z0-9:_-])`, 'gi')
  pattern.lastIndex = from
  let depth = 1
  let match: RegExpExecArray | null
  while ((match = pattern.exec(html)) !== null) {
    const tagEnd = html.indexOf('>', match.index)
    const head = tagEnd === -1 ? html.slice(match.index) : html.slice(match.index, tagEnd + 1)
    if (match[1] === '/') {
      depth--
      if (depth <= 0) return tagEnd === -1 ? html.length : tagEnd + 1
    } else if (!/\/\s*>$/.test(head)) {
      depth++
    }
  }
  return html.length
}

function renderAttributes(tagName: string, source: string): string {
  const allowed = TAG_ATTRS[tagName]
  let output = ''
  for (const attribute of parseAttributes(source)) {
    const name = attribute.name.toLowerCase()
    if (name.startsWith('on')) continue
    if (!GLOBAL_ATTRS.has(name) && !(allowed && allowed.has(name))) continue
    if (!attribute.hasValue) {
      output += ' ' + name
      continue
    }
    if (URL_ATTRS.has(name) && isActiveUrlValue(attribute.value)) continue
    output += ' ' + name + '="' + escapeAttribute(attribute.value) + '"'
  }
  if (tagName === 'a' && output.includes('target=')) {
    // A sanitized link must not keep a script-visible window handle.
    output = output.replace(/target="(?!_blank")[^"]*"/g, 'target="_blank"')
    if (!/\srel="/.test(output)) output += ' rel="noopener noreferrer"'
  }
  return output
}

export function sanitizeModuleHtml(input: string | null | undefined): string {
  const html = typeof input === 'string' ? input : ''
  let output = ''
  let index = 0
  while (index < html.length) {
    const next = html.indexOf('<', index)
    if (next === -1) {
      output += escapeText(html.slice(index))
      break
    }
    output += escapeText(html.slice(index, next))
    if (html.startsWith('<!--', next)) {
      const commentEnd = html.indexOf('-->', next + 4)
      index = commentEnd === -1 ? html.length : commentEnd + 3
      continue
    }
    if (html.startsWith('<!', next) || html.startsWith('<?', next)) {
      const declarationEnd = html.indexOf('>', next)
      index = declarationEnd === -1 ? html.length : declarationEnd + 1
      continue
    }
    const match = TAG_PATTERN.exec(html.slice(next))
    if (!match) {
      // A bare "<" in text: keep it visible instead of guessing a tag.
      output += '&lt;'
      index = next + 1
      continue
    }
    const closing = match[1] === '/'
    const tagName = match[2].toLowerCase()
    const tagEnd = html.indexOf('>', next)
    if (tagEnd === -1) {
      // Unterminated tag: drop the rest rather than emit broken markup.
      break
    }
    const inner = html.slice(next + match[0].length, tagEnd)
    if (DROP_SELF.has(tagName)) {
      index = tagEnd + 1
      continue
    }
    if (DROP_SUBTREE.has(tagName)) {
      index = closing ? tagEnd + 1 : skipSubtree(html, tagName, tagEnd + 1)
      continue
    }
    if (!ALLOWED_TAGS.has(tagName)) {
      index = tagEnd + 1
      continue
    }
    if (closing) {
      output += VOID_TAGS.has(tagName) ? '' : `</${tagName}>`
    } else {
      output += `<${tagName}${renderAttributes(tagName, inner)}>`
    }
    index = tagEnd + 1
  }
  return output
}
