"""Offline WHM parser-boundary regression (no DSO, network, or process execution).

Run: python module/whm/trust_boundary_regression.py
Compiles the production startElement callback against inert extension doubles.
This deliberately does not replace full-server integration tests.
"""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent


def parser_callback():
    source = (ROOT / 'WhmPackage.cpp').read_text(encoding='utf-8')
    return source[source.index('bool WhmPackage::startElement('):
                  source.index('bool WhmPackage::startCharacter(')]


STUBS = r'''
#include <cassert>
#include <cstring>
#include <cstdio>
#include <map>
#include <string>
#include <vector>
using KString = std::string;
using KXmlAttribute = std::map<KString,KString>;
struct KXmlContext { KXmlContext *parent; KString qName; KXmlAttribute attribute; };
#define WhmError(...) ((void)0)
static int created = 0, initialized = 0;
struct WhmExtend {
    KString name, type;
    explicit WhmExtend(const char *t): type(t) { ++created; }
    virtual ~WhmExtend() {}
    const char *getType() { return type.c_str(); }
    bool init(KString &) { ++initialized; return true; }
    bool startElement(KXmlContext *) { return true; }
};
struct WhmShell: WhmExtend {
    WhmShell(): WhmExtend("shell") {}
    void include(WhmShell *) {}
};
struct WhmCore: WhmExtend { WhmCore(): WhmExtend("core") {} };
struct WhmDso: WhmExtend { WhmDso(KString &): WhmExtend("dso") {} };
struct WhmUrl: WhmExtend { WhmUrl(KString &): WhmExtend("url") {} };
struct WhmCommand: WhmExtend {
    bool runAsUser;
    WhmCommand(KString &): WhmExtend("command") {}
};
enum { callScopePrivate, callScopePublic };
struct WhmCallMap {
    KString name;
    int scope = callScopePrivate;
    void addBeforeEvent(WhmExtend *, KXmlAttribute &) {}
    void addAfterEvent(WhmExtend *, KXmlAttribute &) {}
};
struct WhmPackage {
    bool trusted;
    KString version, file;
    WhmCallMap *curCallable = nullptr;
    WhmExtend *curExtend = nullptr;
    std::map<KString,WhmExtend *> extends;
    explicit WhmPackage(bool t): trusted(t) {}
    ~WhmPackage() { for (auto &e: extends) delete e.second; delete curCallable; }
    WhmExtend *findExtend(const KString &name) {
        auto i = extends.find(name); return i == extends.end() ? nullptr : i->second;
    }
    WhmCallMap *newCallMap(const KString &name, const KString &) {
        return findExtend(name) ? new WhmCallMap : nullptr;
    }
    bool startElement(KXmlContext *);
};
'''

CASES = r'''
int main() {
    KXmlContext root{nullptr, "whm", {}};
    for (bool trusted: {false, true}) {
        // A package cannot authorize itself through root XML attributes.
        for (int kind = 0; kind < 4; ++kind) {
            WhmPackage p(trusted);
            root.attribute = {{"trusted", "1"}, {"scope", "public"}};
            assert(p.startElement(&root));
            KXmlContext e{&root, "extend", {{"name", "x"}}};
            if (kind == 0) e.attribute["type"] = "core";
            if (kind == 1) e.attribute["dso"] = "inert-library";
            if (kind == 2) e.attribute["cmd"] = "inert-command";
            if (kind == 3) {
                e.attribute["cmd"] = "inert-command";
                e.attribute["runas"] = "system";
            }
            int before_create = created, before_init = initialized;
            assert(p.startElement(&e) == trusted);
            assert(created - before_create == (trusted ? 1 : 0));
            assert(initialized - before_init == (trusted ? 1 : 0));
        }
        // Public URL remains available; even runas=user commands are denied.
        for (bool command: {false, true}) {
            WhmPackage p(trusted);
            KXmlContext e{&root, "extend", {{"name", "x"}}};
            e.attribute[command ? "cmd" : "url"] = "inert-target";
            e.attribute["runas"] = "user";
            int before_create = created, before_init = initialized;
            assert(p.startElement(&e) == (trusted || !command));
            if (!trusted && command) {
                assert(created == before_create && initialized == before_init);
                continue;
            }
            KXmlContext c{&root, "call", {{"name", "ok"}, {"extend", "x"}, {"scope", "public"}}};
            assert(p.startElement(&c));
            assert(p.curCallable->scope == callScopePublic);
        }
        // All shell modes are denied before construction/init for public requests.
        for (const char *runas: {"", "user", "system"}) {
            WhmPackage p(trusted);
            KXmlContext e{&root, "extend", {{"name", "x"}, {"type", "shell"}, {"runas", runas}}};
            int before_create = created, before_init = initialized;
            assert(p.startElement(&e) == trusted);
            assert(created - before_create == (trusted ? 1 : 0));
            assert(initialized - before_init == (trusted ? 1 : 0));
            if (trusted) {
                KXmlContext commands{&e, "commands", {{"runas", runas}}};
                assert(p.startElement(&commands));
            }
        }
    }
    puts("WHM parser trust cases passed");
}
'''


class TrustBoundaryTests(unittest.TestCase):
    def test_production_parser_before_side_effects(self):
        compiler = shutil.which('g++') or shutil.which('clang++')
        self.assertIsNotNone(compiler, 'a C++11 compiler is required')
        with tempfile.TemporaryDirectory(prefix='whm-trust-') as temp:
            source = pathlib.Path(temp) / 'parser.cpp'
            binary = pathlib.Path(temp) / 'parser.exe'
            source.write_text(STUBS + parser_callback() + CASES, encoding='utf-8')
            subprocess.run([compiler, '-std=c++11', '-Wall', '-Wextra',
                            str(source), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_trust_propagation_and_cache_partition(self):
        service = (ROOT / 'KWhmService.cpp').read_text(encoding='utf-8')
        dispatch = (ROOT / 'WhmCallMap.cpp').read_text(encoding='utf-8')
        manager = (ROOT / 'WhmPackageManage.cpp').read_text(encoding='utf-8')
        self.assertIn('load(provider->getFileName(), context.trusted)', service)
        self.assertIn('load(s.str().c_str(), context->trusted)', dispatch)
        self.assertIn('trusted ? "trusted:" : "public:"', manager)
        self.assertIn('find(key.c_str())', manager)
        self.assertIn('new WhmPackage(trusted)', manager)
        self.assertIn('packages[key] = package', manager)
        gate = dispatch.index('if (!context->trusted &&')
        self.assertLess(gate, dispatch.index('extend->parse_call(callName)'))
        self.assertIn('strcmp(extend->getType(), "core") == 0', dispatch)
        self.assertIn('strcmp(extend->getType(), "dso") == 0', dispatch)
        self.assertIn('strcmp(extend->getType(), "command") == 0', dispatch)
        self.assertIn('strcmp(extend->getType(), "shell") == 0', dispatch)

    def test_public_local_execution_is_unconditionally_denied(self):
        for filename, guard, end in [
                ('WhmCommand.cpp', 'if (!context->trusted)', '\tint ret = WHM_OK;'),
                ('WhmShell.cpp', 'if (!context->trusted)', '\tWhmShellContext *sc = NULL;'),
                ('WhmShellProcess.cpp', 'if (!sc->trusted)', '\tWhmShellCommand *c = command;')]:
            source = (ROOT / filename).read_text(encoding='utf-8')
            start = source.index(guard)
            gate = source[start:source.index(end, start)]
            self.assertNotIn('#if', gate)
            self.assertNotIn('runAsUser', gate)
            self.assertIn('return ', gate)
            self.assertLess(start, source.index(end, start))


if __name__ == '__main__':
    unittest.main(verbosity=2)
