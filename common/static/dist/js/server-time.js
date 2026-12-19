/*
 * Date pickers for schedules and execution windows work in the server's time
 * zone, because the server reads submitted times without an offset that way.
 * Wall-clock times are "YYYY-MM-DD HH:mm" strings.
 *
 * Each form has a hint element (server_time_hint.html) that names the zone and
 * shows the same time in the browser's zone when the two differ.
 */
(function (window) {
    'use strict';

    function wallClock(instant, zone) {
        var parts = {};
        new Intl.DateTimeFormat('en-US', {
            timeZone: zone,
            hourCycle: 'h23',
            year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit'
        }).formatToParts(instant).forEach(function (part) {
            parts[part.type] = part.value;
        });
        return parts.year + '-' + parts.month + '-' + parts.day + ' ' + parts.hour + ':' + parts.minute;
    }

    function asUtc(text) {
        return Date.parse(text.replace(' ', 'T') + ':00Z');
    }

    function ServerTime(hint) {
        this.hint = document.querySelector(hint);
        this.zone = this.hint.getAttribute('data-zone');
    }

    // Current server time.
    ServerTime.prototype.now = function () {
        return wallClock(new Date(), this.zone);
    };

    // The moment a server time stands for.
    ServerTime.prototype.toDate = function (text) {
        var target = asUtc(text);
        var instant = target;
        // The second pass corrects the offset near a daylight saving change.
        for (var i = 0; i < 2; i++) {
            instant += target - asUtc(wallClock(new Date(instant), this.zone));
        }
        return new Date(instant);
    };

    // Show the selected server times in the browser's zone; no arguments clears it.
    ServerTime.prototype.showLocal = function () {
        var self = this;
        var times = Array.prototype.slice.call(arguments);
        var browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        var local = times.map(function (text) {
            return wallClock(self.toDate(text), browserZone);
        });
        var differs = local.join() !== times.join();
        this.hint.querySelector('.local-time').textContent = differs
            ? this.hint.getAttribute('data-local-label') + ' (' + browserZone + '): ' + local.join(' / ')
            : '';
    };

    window.ServerTime = ServerTime;
})(window);
