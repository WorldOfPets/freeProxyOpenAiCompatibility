// Managed by FreeProxyAPI (freeproxy-opencode). Do not edit manually.
import { Plugin } from "@opencode/plugin"

export default Plugin.define({
  id: "freeproxy.sticky",
  async setup(ctx) {
    await ctx.session.hook(
      "http.request",
      (event) => {
        if (event.kind === "primary") {
          event.request.headers.set("X-Agent-Session", event.sessionID)
          event.request.headers.delete("X-FreeProxy-Stateless")
        } else {
          event.request.headers.delete("X-Agent-Session")
          event.request.headers.set("X-FreeProxy-Stateless", "1")
        }
      },
      { providerID: "freeproxy" },
    )
  },
})
