'use strict';

// Core reports terminals from every browser session, including Browser Access.
// An unreachable or older Core must never trap the operator in the app.
function createQuitGuard({ status, confirm }) {
  return async () => {
    let terminals;
    try { ({ terminals } = await status()); } catch { return true; }
    return !Number.isInteger(terminals) || terminals < 1 || confirm(terminals);
  };
}

// Tray balloons exist only on Windows. Show one per run, not on every close.
function createHiddenNotice({ tray, platform, t }) {
  let shown = false;
  return () => {
    if (shown || platform !== 'win32') return;
    shown = true;
    try {
      tray.displayBalloon({ iconType: 'info', title: t('desktop.tray.hidden_title'),
        content: t('desktop.tray.hidden_message') });
    } catch { /* The tray remains usable without its notice. */ }
  };
}

module.exports = { createQuitGuard, createHiddenNotice };
