/*
 * Date pickers for schedules and execution windows work in the server's time
 * zone, because the server reads submitted times without an offset that way.
 * Wall-clock times are "YYYY-MM-DD HH:mm" strings.
 *
 * Load this file after moment and before the pickers.
 *
 * Each form has a hint element (server_time_hint.html) that names the zone and
 * shows the same time in the browser's zone when the two differ.
 */
(function (window) {
    'use strict';

    // daterangepicker builds its dates with moment. UTC keeps them as plain
    // wall-clock times; in the browser's zone, the hour skipped when its clocks
    // go forward could not be picked.
    var moment = window.moment;
    window.moment = Object.assign(function () {
        return moment.utc.apply(moment, arguments);
    }, moment);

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

    function isWallClock(text) {
        return /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(text) && !isNaN(asUtc(text));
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

    // Show server times in the browser's zone; clears it if any is missing or incomplete.
    ServerTime.prototype.showLocal = function () {
        var self = this;
        var times = Array.prototype.slice.call(arguments);
        var local = this.hint.querySelector('.local-time');
        if (!times.length || !times.every(isWallClock)) {
            local.textContent = '';
            return;
        }
        var browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        var localTimes = times.map(function (text) {
            return wallClock(self.toDate(text), browserZone);
        });
        local.textContent = localTimes.join() !== times.join()
            ? this.hint.getAttribute('data-local-label') + ' (' + browserZone + '): ' + localTimes.join(' / ')
            : '';
    };

    window.ServerTime = ServerTime;
})(window);
