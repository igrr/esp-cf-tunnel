# esp-cf-tunnel: Cloudflare Tunnel connector for ESP-IDF

[![Component Registry](https://components.espressif.com/components/igrr/esp-cf-tunnel/badge.svg)](https://components.espressif.com/components/igrr/esp-cf-tunnel) [![CI](https://github.com/igrr/esp-cf-tunnel/actions/workflows/build.yml/badge.svg)](https://github.com/igrr/esp-cf-tunnel/actions/workflows/build.yml) ![ESP-IDF](https://img.shields.io/badge/dynamic/yaml?url=https://raw.githubusercontent.com/igrr/esp-cf-tunnel/main/.github/workflows/build.yml&query=$.jobs.build.strategy.matrix.idf_ver&label=ESP-IDF&logo=espressif&color=E7352C&labelColor=383838) [![cloudflared](https://img.shields.io/badge/dynamic/regex?url=https://raw.githubusercontent.com/igrr/esp-cf-tunnel/main/CLOUDFLARED_VERSION&search=%5CS%2B&label=cloudflared&logo=cloudflare&color=F38020&logoColor=white&labelColor=383838)](CLOUDFLARED_VERSION)

`esp-cf-tunnel` connects an ESP-IDF device directly to the Cloudflare edge over `cloudflared`'s HTTP/2 transport and serves incoming HTTP requests without a separate `cloudflared` host.

## Features

### Supported

- HTTP requests with buffered or streamed request and response bodies
- WebSockets
- Up to four redundant edge connections with automatic reconnection and drain handling
- Routing by dashboard ingress rules and proxying to hosts on the local network (HTTP/1.1, WebSockets, and TCP over WebSocket for `cloudflared access`)

### Not Supported

- QUIC transport (uses HTTP/2 over TLS 1.3 only)
- Private network routing (WARP)
- `https://` and `wss://` proxy origins, Unix domain sockets, and `cloudflared` built-in services (`hello_world`, `bastion`, `socks5`)

## Usage

Add the component to an ESP-IDF project and enable TLS 1.3 (`CONFIG_MBEDTLS_SSL_PROTO_TLS1_3=y`, required by the Cloudflare edge):

```sh
idf.py add-dependency "igrr/esp-cf-tunnel"
```

Create a remotely managed tunnel in the Cloudflare dashboard, configure a public hostname for it, and pass the tunnel token to `cft_tunnel_start()`. By default, `on_request` receives every request routed to the tunnel regardless of the configured service URL.

```c
#include "cf_tunnel_esp.h"

static void on_request(void *arg, cft_stream_t *s, const cft_request_t *req)
{
    cft_stream_respond(s, 200, "text/plain", "hello\n", 6);
}

cft_tunnel_config_t cfg = {
    .token = tunnel_token,
    .on_request = on_request,
};
cft_tunnel_handle_t tunnel;
ESP_ERROR_CHECK(cft_tunnel_start(&cfg, &tunnel));
```

`on_request` runs on the tunnel task when request headers arrive. From this callback, a handler can:

- Respond immediately with `cft_stream_respond()`.
- Buffer the request body with `cft_stream_read_body()`.
- Stream the request and response with `cft_stream_set_handlers()`, `cft_stream_send_headers()`, `cft_stream_write()`, and `cft_stream_end()`.
- Accept a WebSocket (`req->is_websocket`) with `cft_ws_accept()` and exchange messages with `on_ws_message` and `cft_ws_send()`.

```c
static void ws_message(cft_stream_t *s, void *ctx, cft_ws_opcode_t op,
                       const uint8_t *data, size_t len)
{
    cft_ws_send(s, op, data, len); /* echo */
}

    /* in on_request */
    if (req->is_websocket) {
        cft_stream_handlers_t h = {.on_ws_message = ws_message};
        cft_stream_set_handlers(s, &h, NULL);
        cft_ws_accept(s, NULL);
    }
```

All stream functions must be called from the tunnel task; use `cft_tunnel_post()` to send responses or WebSocket messages from another task. See [API.md](API.md) for the complete API reference, connection lifecycle, and stream callback details, and `examples/tunnel_ethernet` and `test_apps/host/main.c` for full handler examples.

### Reaching Other Devices

Enable `use_ingress_rules` to route requests by the public hostname rules configured in the Cloudflare dashboard:

| Service in the dashboard | Handled by |
|---|---|
| `http://localhost:PORT`, `http://127.0.0.1:PORT` | `on_request` on the device (`req->service` holds the matched URL) |
| `http://HOST:PORT`, `ws://HOST:PORT` | HTTP/1.1 proxy to that host, including WebSockets |
| `ssh://`, `rdp://`, `smb://`, `tcp://HOST:PORT` | TCP over WebSocket, compatible with `cloudflared access ssh/rdp/tcp` |
| `http_status:CODE` | Empty response with the specified HTTP status code |

```c
cft_tunnel_config_t cfg = {
    .token = tunnel_token,
    .on_request = on_request,   /* for services on localhost */
    .use_ingress_rules = true,
};
```

Individual requests can also be forwarded from `on_request` with `cft_stream_proxy()`. Because anyone who can edit the tunnel in the Cloudflare dashboard can point rules at hosts on the device's local network, protect public hostnames with Cloudflare Access as you would with `cloudflared`. See [API.md](API.md) for ingress rule matching, limits, and proxy behavior.

## Example

`examples/tunnel_ethernet` reads the tunnel token from a `.env` file in the example directory using [nvs-dotenv](https://components.espressif.com/components/igrr/nvs-dotenv). The build packs `.env` into an NVS partition image (`dotenv`), and `idf.py flash` writes it to the device alongside the application.

```sh
cd examples/tunnel_ethernet
cp .env.example .env    # then set TUNNEL_TOKEN
idf.py build flash monitor
```

`.env` is ignored by git. `TUNNEL_TOKEN` is the same environment variable name used by `cloudflared`.

## Configuration and Tuning

For TLS buffer settings, PSRAM and hardware AES DMA considerations, memory limits, Kconfig options, and lwIP/HTTP/2 throughput tuning, see [docs/configuration.md](docs/configuration.md).

## Development and Testing

For internal protocol details, repository layout, the Linux host runner, sanitizer and fault-injection tests, and the hardware stress test suite, see [docs/development.md](docs/development.md).

## Contributing

1. Format commit messages according to [Conventional Commits](https://www.conventionalcommits.org/); [commitizen](https://commitizen-tools.github.io/commitizen/) (`cz commit`) can generate them.
2. Install the pre-commit hooks before making changes: `pre-commit install`. The hooks format C source files with `astyle` and regenerate [API.md](API.md) from the public headers using Doxygen.
3. Run `cz bump` to update `CHANGELOG.md` and tag a release; pushing a `v*` tag triggers the GitHub Actions workflow that publishes the component to the ESP Component Registry.

## License

Apache 2.0, see [LICENSE.txt](LICENSE.txt). The Cap'n Proto schemas in `test_apps/host/schemas` retain their upstream licenses (see `test_apps/host/schemas/README.md`).
