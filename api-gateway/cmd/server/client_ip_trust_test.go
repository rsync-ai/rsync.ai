package main

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
)

// TestClientIPCannotBeForgedByAForwardingHeader pins SEC-M-07 for every
// deployment shape: c.ClientIP() keys the per-IP auth brute-force limiter, so a
// header the client writes itself must never decide it. The v0.3.0 self-host
// left gin.Default()'s trust-every-proxy setting in place, so rotating
// X-Forwarded-For gave a fresh limiter bucket per request (rel030 vm_xff:
// 429 without the header, 401 with it).
//
// Bug class: a client IP read from a header the TCP peer controls. Each row is
// one shape: self-host direct, self-host behind a named proxy, a bad override,
// and cloud behind Cloudflare.
func TestClientIPCannotBeForgedByAForwardingHeader(t *testing.T) {
	gin.SetMode(gin.TestMode)
	cases := []struct {
		name       string
		cloudflare string // RSYNC_TRUST_CLOUDFLARE
		proxies    string // RSYNC_TRUSTED_PROXY_CIDRS
		peer       string
		headers    map[string]string
		want       string
	}{
		{"self-host: forged XFF from a docker-bridge peer is ignored", "false", "",
			"172.18.0.1:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "172.18.0.1"},
		{"self-host: forged XFF from a public peer is ignored", "false", "",
			"198.51.100.9:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "198.51.100.9"},
		{"self-host: forged X-Real-IP is ignored", "false", "",
			"198.51.100.9:40000", map[string]string{"X-Real-IP": "203.0.113.1"}, "198.51.100.9"},
		{"self-host: forged CF-Connecting-IP is ignored", "false", "",
			"198.51.100.9:40000", map[string]string{"CF-Connecting-IP": "203.0.113.1"}, "198.51.100.9"},
		{"self-host behind a named proxy: the proxy's appended entry wins, the forged one does not", "false", "172.16.0.0/12",
			"172.18.0.1:40000", map[string]string{"X-Forwarded-For": "203.0.113.1, 198.51.100.7"}, "198.51.100.7"},
		{"self-host behind a named proxy: a peer outside the list still cannot forge", "false", "172.16.0.0/12",
			"198.51.100.9:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "198.51.100.9"},
		{"self-host: an unparseable override fails closed", "false", "not-a-cidr",
			"172.18.0.1:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "172.18.0.1"},
		{"cloud: CF-Connecting-IP is the client", "", "",
			"172.18.0.5:40000", map[string]string{"CF-Connecting-IP": "203.0.113.50"}, "203.0.113.50"},
		{"cloud: no CF header, forged XFF from a non-Cloudflare peer is ignored", "", "",
			"172.18.0.5:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "172.18.0.5"},
		{"cloud: XFF from a Cloudflare edge peer is believed", "", "",
			"173.245.48.5:40000", map[string]string{"X-Forwarded-For": "203.0.113.9"}, "203.0.113.9"},
		{"cloud: an unparseable override fails closed to the Cloudflare ranges", "", "not-a-cidr",
			"172.18.0.5:40000", map[string]string{"X-Forwarded-For": "203.0.113.1"}, "172.18.0.5"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("RSYNC_TRUST_CLOUDFLARE", tc.cloudflare)
			t.Setenv("RSYNC_TRUSTED_PROXY_CIDRS", tc.proxies)

			r := gin.Default() // the constructor main() uses
			configureClientIPTrust(r)
			var got string
			r.GET("/ip", func(c *gin.Context) { got = c.ClientIP() })

			req := httptest.NewRequest(http.MethodGet, "/ip", nil)
			req.RemoteAddr = tc.peer
			for k, v := range tc.headers {
				req.Header.Set(k, v)
			}
			r.ServeHTTP(httptest.NewRecorder(), req)
			if got != tc.want {
				t.Fatalf("ClientIP() = %q, want %q", got, tc.want)
			}
		})
	}
}
