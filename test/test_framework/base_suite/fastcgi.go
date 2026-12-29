package base_suite

import (
	"net/http"
	"strconv"
	"strings"
	"test_framework/common"
	"time"
)

// test_child checks X-Time against every request on the shared FastCGI connection.
var fastCGISequence int

func nextFastCGISequence() string {
	value := strconv.Itoa(fastCGISequence)
	fastCGISequence++
	return value
}

func check_fastcgi() {
	common.Get("/fastcgi/304.test", map[string]string{"x-time": nextFastCGISequence()}, func(resp *http.Response, err error) {
		common.AssertSame(common.Read(resp), "hello")
		common.Assert("x-cache-miss", strings.Contains(resp.Header.Get("X-Cache"), "MISS "))
	})
	time.Sleep(time.Millisecond * 200)
	common.Get("/fastcgi/304.test", map[string]string{"pragma": "no-cache", "x-time": nextFastCGISequence()}, func(resp *http.Response, err error) {
		common.AssertSame(common.Read(resp), "hello")
		common.Assert("x-cache-hit", strings.Contains(resp.Header.Get("X-Cache"), "HIT "))
	})
	time.Sleep(time.Millisecond * 200)
	common.Get("/fastcgi/304.test", map[string]string{"pragma": "no-cache", "x-time": nextFastCGISequence()}, func(resp *http.Response, err error) {
		common.AssertSame(common.Read(resp), "hello")
		common.Assert("x-cache-hit", strings.Contains(resp.Header.Get("X-Cache"), "HIT "))
	})
}
