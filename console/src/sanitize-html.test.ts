import { describe, expect, it } from 'vitest'
import { sanitizeModuleHtml } from './sanitize-html'

describe('module summary sanitizer', () => {
  it('keeps the formatting the modules actually emit', () => {
    expect(sanitizeModuleHtml('<b>a</b><br><font color=\'red\'>failed</font>'))
      .toBe('<b>a</b><br><font color="red">failed</font>')
  })

  it('removes script subtrees together with their text', () => {
    expect(sanitizeModuleHtml('x<script>alert(1)</script>y')).toBe('xy')
    expect(sanitizeModuleHtml('<SCRIPT type="text/javascript">alert(1)</SCRIPT>z')).toBe('z')
    expect(sanitizeModuleHtml('<script>alert(1)<script>alert(2)</script>')).toBe('')
  })

  it('drops disallowed elements instead of trusting them', () => {
    expect(sanitizeModuleHtml('<img src=x onerror=alert(1)>')).toBe('')
    expect(sanitizeModuleHtml('<iframe src="//evil"></iframe>after')).toBe('after')
    expect(sanitizeModuleHtml('<svg><script>alert(1)</script></svg>')).toBe('')
    expect(sanitizeModuleHtml('<input value="x">text')).toBe('text')
  })

  it('strips every event handler attribute', () => {
    expect(sanitizeModuleHtml('<div onclick="alert(1)" onmouseover=alert(2)>t</div>')).toBe('<div>t</div>')
  })

  it('drops unknown attributes but keeps allow-listed ones', () => {
    expect(sanitizeModuleHtml('<td colspan="2" data-x="1" nowrap>c</td>'))
      .toBe('<td colspan="2" nowrap>c</td>')
  })

  it('rejects active URL schemes, including encoded and split forms', () => {
    expect(sanitizeModuleHtml('<a href="javascript:alert(1)">x</a>')).toBe('<a>x</a>')
    expect(sanitizeModuleHtml('<a href="&#106;avascript:alert(1)">x</a>')).toBe('<a>x</a>')
    expect(sanitizeModuleHtml('<a href="java&#9;script:alert(1)">x</a>')).toBe('<a>x</a>')
    expect(sanitizeModuleHtml('<a href="JaVaScRiPt:alert(1)">x</a>')).toBe('<a>x</a>')
    expect(sanitizeModuleHtml('<a href="data:text/html;base64,PHN2Zz4=">x</a>')).toBe('<a>x</a>')
    expect(sanitizeModuleHtml('<a href="https://example.test/a?b=1&amp;c=2">x</a>'))
      .toBe('<a href="https://example.test/a?b=1&amp;c=2">x</a>')
    expect(sanitizeModuleHtml('<a href="/core.whm?call=edit">x</a>')).toBe('<a href="/core.whm?call=edit">x</a>')
  })

  it('hardens links that open a new window', () => {
    expect(sanitizeModuleHtml('<a href="https://a.test" target="_top">x</a>'))
      .toBe('<a href="https://a.test" target="_blank" rel="noopener noreferrer">x</a>')
  })

  it('escapes stray angle brackets and removes comments', () => {
    expect(sanitizeModuleHtml('a < b')).toBe('a &lt; b')
    expect(sanitizeModuleHtml('a<!-- hidden -->b')).toBe('ab')
    expect(sanitizeModuleHtml('a<')).toBe('a&lt;')
  })

  it('drops unterminated tags and unknown closing tags', () => {
    expect(sanitizeModuleHtml('text<span class="x')).toBe('text')
    expect(sanitizeModuleHtml('a</blink>b')).toBe('ab')
  })

  it('is stable on repeated application', () => {
    const once = sanitizeModuleHtml('<div class="a"><a href="javascript:1">x</a><b>y</b></div>')
    expect(sanitizeModuleHtml(once)).toBe(once)
  })

  it('treats null and undefined as empty', () => {
    expect(sanitizeModuleHtml(null)).toBe('')
    expect(sanitizeModuleHtml(undefined)).toBe('')
  })
})
