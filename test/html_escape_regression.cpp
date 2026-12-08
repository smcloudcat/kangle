// Real KHtmlEscape regression. No substitute implementation.
#include <stdio.h>
#include <string.h>
#include <string>
#include "KStringBuf.h"
#include "KHtmlEscape.h"

static int checks = 0;

// KStringBuf::buf() is not guaranteed to be terminated, so comparisons use the
// reported length instead of strcmp.
static std::string contents(KStringBuf& out) {
	if (out.buf() == nullptr) {
		return std::string();
	}
	return std::string(out.buf(), (size_t)out.size());
}

static void expect(const char* input, const char* want, const char* label) {
	KStringBuf out;
	if (input == nullptr) {
		khtml_escape_write(out, input);
	} else {
		khtml_escape_write(out, input, strlen(input));
	}
	std::string got = contents(out);
	if (got != want) {
		printf("FAIL: %s\n  input=[%s]\n  want =[%s]\n  got  =[%s]\n",
			label, input ? input : "(null)", want, got.c_str());
		exit(1);
	}
	++checks;
}

int main() {
	// The value an administrator could store in a redirect target.
	expect("<img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)&gt;",
		"tag delimiters are escaped");
	expect("a&b", "a&amp;b", "ampersand is escaped so an entity cannot be injected");
	expect("x\"y'z", "x&quot;y&#39;z", "quotes are escaped for attribute safety");
	expect("plain text", "plain text", "plain text is unchanged");
	expect("", "", "empty input stays empty");
	expect(nullptr, "", "null input is treated as empty");
	expect("<>\"&'", "&lt;&gt;&quot;&amp;&#39;", "every escaping character in one value");
	// An existing character reference must keep its meaning: only the ampersand
	// is escaped, so the browser still shows "&lt;b&gt;" as text.
	KStringBuf once;
	khtml_escape_write(once, "&lt;b&gt;", strlen("&lt;b&gt;"));
	if (contents(once) != "&amp;lt;b&amp;gt;") {
		printf("FAIL: existing reference must only have its ampersand escaped, got [%s]\n",
			contents(once).c_str());
		return 1;
	}
	++checks;
	// Long values must not be truncated by the write loop.
	char big[512];
	for (int i = 0; i < 511; ++i) {
		big[i] = (i % 2) ? '<' : 'a';
	}
	big[511] = '\0';
	KStringBuf huge;
	khtml_escape_write(huge, big, strlen(big));
	// Every '<' becomes "&lt;", so each one adds three bytes.
	if ((size_t)huge.size() != strlen(big) + 255 * 3) {
		printf("FAIL: long value length mismatch, got %d\n", huge.size());
		return 1;
	}
	++checks;
	// The attribute wrapper must escape the same five characters, so a value
	// cannot close the attribute it is written into, and must keep the exact
	// textual form the raw stream used to produce for non-string values.
	struct {
		const char* input;
		const char* want;
		const char* label;
	} attr_cases[] = {
		{ "x' onfocus='alert(1)", "x&#39; onfocus=&#39;alert(1)", "single quote cannot close the attribute" },
		{ "x\" onfocus=\"alert(1)", "x&quot; onfocus=&quot;alert(1)", "double quote cannot close the attribute" },
		{ "</textarea><script>alert(1)</script>", "&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;", "textarea cannot be closed" },
		{ "plain", "plain", "plain value is unchanged" },
		{ "", "", "empty value stays empty" },
	};
	for (auto& c : attr_cases) {
		KStringBuf out;
		out << KHtmlAttrValue(c.input);
		if (contents(out) != c.want) {
			printf("FAIL: %s\n  input=[%s]\n  want =[%s]\n  got  =[%s]\n",
				c.label, c.input, c.want, contents(out).c_str());
			return 1;
		}
		++checks;
	}
	// Numbers keep the formatting the raw stream used, so escaping changes
	// nothing for them.
	{
		KStringBuf out;
		out << KHtmlAttrValue(1800) << "|" << KHtmlAttrValue(-7);
		if (contents(out) != "1800|-7") {
			printf("FAIL: numeric attribute value changed, got [%s]\n", contents(out).c_str());
			return 1;
		}
		++checks;
	}
	// A std::string value is accepted directly.
	{
		std::string value("a'b");
		KStringBuf out;
		out << KHtmlAttrValue(value);
		if (contents(out) != "a&#39;b") {
			printf("FAIL: std::string attribute value not escaped, got [%s]\n", contents(out).c_str());
			return 1;
		}
		++checks;
	}
	printf("PASS: %d KHtmlEscape checks\n", checks);
	return 0;
}
