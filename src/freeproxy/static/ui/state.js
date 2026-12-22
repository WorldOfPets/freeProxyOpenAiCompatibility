const listeners = new Set();

export const gatewayState = {
  status: "checking",
  paused: false,
  online: false,
  overview: null,
};

export function subscribeGateway(listener) {
  listeners.add(listener);
  try {
    listener({ ...gatewayState });
  } catch (error) {
    // A broken listener must not stop other subscribers.
  }
  return () => listeners.delete(listener);
}

export function updateGateway(patch) {
  Object.assign(gatewayState, patch);
  const snapshot = { ...gatewayState };
  for (const listener of Array.from(listeners)) {
    try {
      listener(snapshot);
    } catch (error) {
      // Keep notifying the remaining listeners.
    }
  }
}
