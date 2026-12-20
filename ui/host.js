(() => {
  "use strict";
  const api = window.mygo;
  const niceHost = {
    call: (method, args = []) => api.call("Host.Call", method, args),
    onEvent: listener => api.on("nice-workflow", raw => {
      let event;
      try {
        event = typeof raw === "string" ? JSON.parse(raw) : raw;
      } catch {
        return;
      }
      listener(event);
    }),
  };
  Object.defineProperty(window, "niceHost", { value: Object.freeze(niceHost) });
})();
