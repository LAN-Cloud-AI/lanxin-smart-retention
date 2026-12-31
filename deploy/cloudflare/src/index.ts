import { DurableObject } from "cloudflare:workers";

interface Env {
  DEMO_CONTAINER: DurableObjectNamespace<LanxinDemoContainer>;
}

const INACTIVITY_TIMEOUT_MS = 5 * 60 * 1000;
const CONTAINER_PORT = 8080;

export class LanxinDemoContainer extends DurableObject<Env> {
  private starting: Promise<void> | undefined;
  private monitoring: Promise<void> | undefined;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const container = ctx.container;
    if (container && container.running) {
      void ctx.blockConcurrencyWhile(() =>
        container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS),
      );
      this.observeExit();
    }
  }

  async fetch(request: Request): Promise<Response> {
    this.starting ??= this.startAndWaitForPort().finally(() => {
      this.starting = undefined;
    });
    await this.starting;

    const origUrl = new URL(request.url);
    const origHost = origUrl.hostname;
    const targetUrl = new URL(request.url);
    targetUrl.protocol = "http:";
    targetUrl.host = "container";

    const headers = new Headers(request.headers);
    headers.delete("host");
    headers.set("x-lanxin-host", origHost);
    headers.set("x-forwarded-host", origHost);
    headers.set("x-forwarded-proto", "https");

    const init: RequestInit = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }

    const forwarded = new Request(targetUrl.toString(), init);
    return this.ctx.container!.getTcpPort(CONTAINER_PORT).fetch(forwarded);
  }

  private async startAndWaitForPort(): Promise<void> {
    const container = this.ctx.container!;
    if (!container.running) {
      container.start({
        image: container.images.base,
        instance: { vcpu: 0.5, memoryMib: 1536, diskMb: 2048 },
        enableInternet: false,
      });
    }
    this.observeExit();
    await container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS);

    const port = container.getTcpPort(CONTAINER_PORT);
    let lastError: unknown;
    for (let attempt = 0; attempt < 150; attempt++) {
      try {
        const res = await port.fetch("http://container/__health", {
          signal: AbortSignal.timeout(1000),
        });
        await res.body?.cancel();
        if (res.ok) {
          return;
        }
        lastError = new Error(`Health status ${res.status}`);
      } catch (err) {
        lastError = err;
      }
      await scheduler.wait(300);
    }
    throw new Error("Demo container did not become ready on port 8080", {
      cause: lastError,
    });
  }

  private observeExit(): void {
    if (this.monitoring) return;
    this.monitoring = this.ctx
      .container!.monitor()
      .then(() => console.log(JSON.stringify({ event: "container_exit", ok: true })))
      .catch((error: unknown) =>
        console.error(JSON.stringify({ event: "container_exit", ok: false, error: String(error) })),
      )
      .finally(() => {
        this.monitoring = undefined;
      });
    this.ctx.waitUntil(this.monitoring);
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/__worker_health") {
      return new Response("ok\n", { headers: { "content-type": "text/plain" } });
    }
    const stub = env.DEMO_CONTAINER.getByName("singleton");
    return stub.fetch(request);
  },
};
