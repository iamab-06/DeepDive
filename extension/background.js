// Opens the DEEPDIVE side panel when the user clicks the extension icon.
chrome.sidePanel
  .setPanelBehavior({ openPanelOnActionClick: true })
  .catch((err) => console.error("DEEPDIVE sidePanel setup failed:", err));
