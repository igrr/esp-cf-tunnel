# Configuration and Tuning

This document covers TLS configuration, memory and PSRAM usage, throughput tuning, and Kconfig options for `esp-cf-tunnel`. For basic usage, see [README.md](../README.md); for runtime fields in `cft_tunnel_config_t`, see [API.md](../API.md).

## TLS Configuration

The component requires `CONFIG_MBEDTLS_SSL_PROTO_TLS1_3=y` because the Cloudflare edge rejects TLS 1.2.

While the edge sends full 16 KiB TLS records, outgoing records from the device are smaller. Setting `CONFIG_MBEDTLS_ASYMMETRIC_CONTENT_LEN=y` and `CONFIG_MBEDTLS_SSL_OUT_CONTENT_LEN=4096` reduces the mbedTLS output buffer for each connection. (`CONFIG_MBEDTLS_DYNAMIC_BUFFER` cannot be combined with TLS 1.3 in ESP-IDF 5.x.)

## Memory and PSRAM

Besides the base TLS and HTTP/2 session state for each connection, active streams allocate memory proportional to traffic:

- Each open stream (HTTP request or WebSocket) allocates headers and `nghttp2` stream state.
- Outgoing response data is queued in segments of at most 4 KiB, avoiding large contiguous allocations on a fragmented heap. Handlers streaming large responses should write chunks from `on_writable` instead of queuing the entire body at once.
- The edge can send up to `stream_window` bytes of a request body before flow control pauses the stream (`cft_stream_pause_body()` or a slow proxied origin). Only the paused stream stops; other streams on the connection continue receiving data.
- Each proxied request buffers up to `proxy_buffer_size` bytes in each direction, in addition to data buffered in the lwIP receive window (`CONFIG_LWIP_TCP_WND_DEFAULT`). If a proxied origin accepts no data for 30 seconds, the proxy aborts the transfer.

### PSRAM and Hardware AES DMA

When PSRAM is enabled in heap capabilities, `CONFIG_CF_TUNNEL_USE_PSRAM` (enabled by default) allocates tunnel-owned data and `nghttp2` session state from PSRAM, falling back to internal RAM if PSRAM is unavailable or exhausted.

On chips where mbedTLS encrypts TLS records with the hardware AES DMA engine (such as the ESP32-P4), each record allocates DMA descriptors from internal RAM. If internal RAM is exhausted during peak traffic, the TLS write fails and the connection reconnects. To prevent internal RAM exhaustion:

- Enable PSRAM (as configured in `examples/tunnel_ethernet/sdkconfig.defaults`): allocations above 1 KiB, lwIP buffers, and mbedTLS buffers are placed in PSRAM, while `CONFIG_SPIRAM_MALLOC_RESERVE_INTERNAL` reserves 64 KiB of internal RAM for AES and Ethernet DMA descriptors.
- On boards without PSRAM, set `CONFIG_MBEDTLS_HARDWARE_AES=n` to perform AES in software without DMA descriptor allocations, at the cost of lower throughput. (Disabling only `CONFIG_MBEDTLS_HARDWARE_GCM` is insufficient with mbedTLS 4 in ESP-IDF 6, which still uses the AES DMA engine for GCM.)

### Low-Memory Handling

When free heap drops below `CONFIG_CF_TUNNEL_MIN_FREE_HEAP` (32 KiB by default), the connector rejects new requests with HTTP 503 so existing connections and streams can complete. If queuing response data fails due to an allocation error, the stream is reset with `RST_STREAM`. Size `max_concurrent_streams`, `max_origin_connections`, `num_connections`, and `stream_window` to match available RAM.

## Throughput Tuning

Connection throughput is bounded by the TCP and HTTP/2 window sizes divided by the round-trip time to the edge. With ESP-IDF's default 5760-byte lwIP TCP windows, throughput is limited by TCP flow control. The following settings adjust transfer speed and buffer allocation:

| Setting | Effect |
|---|---|
| `CONFIG_LWIP_TCP_WND_DEFAULT`, `CONFIG_LWIP_TCP_SND_BUF_DEFAULT` | Increasing the TCP window and send buffer (for example to 32768) raises download and upload throughput. Increase `CONFIG_LWIP_TCP_RECVMBOX_SIZE` and `CONFIG_LWIP_TCPIP_RECVMBOX_SIZE` (for example to 64) alongside them. |
| `stream_window` | Per-stream HTTP/2 receive window (64 KiB by default). Bounds upload throughput once the lwIP TCP window is large enough, and sets the maximum request body data buffered for a paused stream. |
| `proxy_buffer_size` | Per-direction buffer for each proxied request (16 KiB by default). Larger values reduce read/write stalls on fast origins. |

Idle heap usage does not change with these window settings; buffers grow only while transfers are active. `examples/tunnel_ethernet` configures PSRAM, 32 KiB lwIP windows, and a 128 KiB `stream_window` in its `sdkconfig.defaults` and `Kconfig.projbuild`.

## Kconfig Options

| Option | Default | Description |
|---|---|---|
| `CONFIG_CF_TUNNEL_USE_PSRAM` | `y` (when PSRAM is enabled) | Allocate tunnel-owned data and `nghttp2` session state in PSRAM, falling back to internal RAM. Task stacks and SDK-managed allocations are unchanged. |
| `CONFIG_CF_TUNNEL_TASK_STACK_SIZE` | `8192` | Stack size in bytes of the task started by `cft_tunnel_start()`. Request handlers run on this task. |
| `CONFIG_CF_TUNNEL_TASK_PRIORITY` | `5` | FreeRTOS priority of the tunnel task. |
| `CONFIG_CF_TUNNEL_MIN_FREE_HEAP` | `32768` | Free heap threshold in bytes below which new requests receive HTTP 503. Set to `0` to disable the check. |
