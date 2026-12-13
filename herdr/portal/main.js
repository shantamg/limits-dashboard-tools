// Opens the portal in the default browser, then closes. No UI of its own.
import { View, div } from "gpui-kit";
import { checking, closeOverlay, exec, notify, props } from "herdr";

const PORTAL = ""; // Set a local HTTPS destination before installation.

export default class Portal extends View {
  init(_props, cx) {
    if (checking()) return;
    const overlay = props()?.overlay;
    cx.spawn(async () => {
      let opened = false;
      try {
        opened = PORTAL.startsWith("https://") && (await exec("/usr/bin/open", [PORTAL], { on: null })).code === 0;
      } catch {}
      if (!opened) notify({ title: "portal", body: "Could not open " + PORTAL, level: "error" });
      if (overlay) closeOverlay(overlay);
    });
  }

  render() {
    return div();
  }
}
