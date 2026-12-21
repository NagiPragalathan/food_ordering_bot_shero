/* The team's notifications as browser push (app/services/push.py).
   Served at /push-sw.js (and /dst/push-sw.js) so its scope is the whole
   dashboard of that business. It only shows what the server pushed and opens
   the Notifications page on a click: it caches nothing and touches no page. */
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) { event.waitUntil(self.clients.claim()); });

self.addEventListener('push', function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (error) { data = {}; }
  var title = data.title || 'Shero: new notification';
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || '',
    tag: data.tag || undefined,
    renotify: Boolean(data.tag),
    icon: '/static/brand/shero-logo-192.png',
    badge: '/static/brand/shero-logo-192.png',
    data: { url: data.url || '/admin/notifications' }
  }));
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || '/admin/notifications';
  var admin = url.split('/admin')[0] + '/admin';     // this business's dashboard: /admin or /dst/admin
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (open) {
    for (var i = 0; i < open.length; i += 1) {
      var tab = open[i];
      if (new URL(tab.url).pathname.indexOf(admin) === 0 && 'focus' in tab) {
        return tab.focus().then(function (shown) {
          return shown && shown.navigate ? shown.navigate(url) : null;
        }).catch(function () { return self.clients.openWindow(url); });
      }
    }
    return self.clients.openWindow(url);
  }));
});
