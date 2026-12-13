/* 同舟 SyncArk 的 service worker
   只为一个目的：让控制台能被「添加到主屏幕」当 App 用。
   这里不缓存页面 —— 同步状态每秒都可能变，旧壳子比白屏更误导。
   断网时就直说断网，交给页面自己的报错。 */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  // 什么都不接管，走默认网络请求；保留 fetch 监听是 PWA 可安装的前提
});
