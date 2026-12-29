## v0.1.0 (2026-12-29)

Initial release.

- Cloudflare Tunnel connector for ESP-IDF (`>=5.4`) using `cloudflared`'s HTTP/2 transport over TLS 1.3 (synced with `cloudflared` 2026.12.2)
- HTTP requests with immediate responses, buffered request bodies, and streamed request/response bodies with HTTP/2 flow control
- WebSocket support (`cft_ws_accept()`, `cft_ws_send()`, `cft_ws_close()`) with frame reassembly, ping/pong, and close handshake
- Up to four redundant edge connections with automatic reconnection, graceful drain handling, and stable MAC-derived connector IDs
- Dashboard ingress rule routing (`use_ingress_rules`) and proxying to local network hosts (`http://`, `ws://`, `ssh://`, `rdp://`, `smb://`, `tcp://`, `http_status:`)
- PSRAM allocation support (`CONFIG_CF_TUNNEL_USE_PSRAM`), low-memory load shedding (`CONFIG_CF_TUNNEL_MIN_FREE_HEAP`), and configurable stream/proxy windows
- ESP32-P4 Ethernet example (`examples/tunnel_ethernet`) and Linux host/sanitizer/chaos test suite
