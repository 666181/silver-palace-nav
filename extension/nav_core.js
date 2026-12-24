(function (root) {
  "use strict";

  const MIN_TRAIL_STEP_PX = 8;
  const JUMP_SPLIT_PX = 200;
  const MAX_TRAIL_POINTS = 300;

  function nextReconnectDelayMs(attempt) {
    const step = Math.max(0, Number(attempt) || 0);
    return Math.min(8000, 1000 * Math.pow(2, Math.min(step, 4)));
  }

  // 将 0~360° 朝向展开为连续角度，避免跨正北（355° <-> 5°）时 CSS 过渡反向旋转近一圈
  function unwrapHeadingDeg(prevDeg, targetDeg) {
    if (!Number.isFinite(targetDeg)) {
      return Number.isFinite(prevDeg) ? prevDeg : 0;
    }
    if (!Number.isFinite(prevDeg)) {
      return targetDeg;
    }
    const delta = ((((targetDeg - prevDeg) % 360) + 540) % 360) - 180;
    return prevDeg + delta;
  }

  function computeHudPlacement(opts) {
    const sewerDrawerOpen = Boolean(opts && opts.sewerDrawerOpen);
    const mapAttached = Boolean(opts && opts.mapAttached);
    return {
      dockSide: sewerDrawerOpen ? "left" : "right",
      showReloadBanner: !mapAttached,
    };
  }

  class NavController {
    constructor(deps) {
      this._deps = deps || {};
      this.autoFollow = true;
      this.lastPose = null;
      this._segments = [];
      this._totalPoints = 0;
    }

    getTrailSegments() {
      return this._segments.map((seg) => seg.slice());
    }

    clearTrail() {
      this._segments = [];
      this._totalPoints = 0;
    }

    onUserDragStart() {
      this.autoFollow = false;
    }

    setAutoFollow(enabled) {
      this.autoFollow = Boolean(enabled);
      if (this.autoFollow && this.lastPose) {
        this._panNow(this.lastPose.lat, this.lastPose.lng);
      }
    }

    recenter() {
      this.autoFollow = true;
      if (this.lastPose) {
        this._panNow(this.lastPose.lat, this.lastPose.lng);
      }
    }

    _panNow(lat, lng) {
      if (typeof this._deps.panTo === "function") {
        this._deps.panTo(lat, lng);
      }
    }

    _shouldPan(lat, lng) {
      if (!this.autoFollow) return false;
      if (typeof this._deps.isOutsideDeadzone === "function") {
        return Boolean(this._deps.isOutsideDeadzone(lat, lng));
      }
      return true;
    }

    _appendTrailPoint(lat, lng) {
      if (this._segments.length === 0) {
        this._segments.push([[lat, lng]]);
        this._totalPoints = 1;
        return;
      }
      const cur = this._segments[this._segments.length - 1];
      const prev = cur[cur.length - 1];
      const dist = Math.hypot(lat - prev[0], lng - prev[1]);
      if (dist < MIN_TRAIL_STEP_PX) {
        return;
      }
      if (dist > JUMP_SPLIT_PX) {
        this._segments.push([[lat, lng]]);
      } else {
        cur.push([lat, lng]);
      }
      this._totalPoints += 1;

      while (this._totalPoints > MAX_TRAIL_POINTS && this._segments.length > 0) {
        const first = this._segments[0];
        first.shift();
        this._totalPoints -= 1;
        if (first.length === 0) {
          this._segments.shift();
        }
      }
    }

    applyPose(pose) {
      if (!pose || typeof pose.lat !== "number" || typeof pose.lng !== "number") {
        return;
      }
      this.lastPose = pose;
      if (pose.state === "tracking") {
        this._appendTrailPoint(pose.lat, pose.lng);
        if (this._shouldPan(pose.lat, pose.lng)) {
          this._panNow(pose.lat, pose.lng);
        }
      }
    }
  }

  const exported = {
    NavController,
    nextReconnectDelayMs,
    unwrapHeadingDeg,
    computeHudPlacement,
  };

  root.__SP_NAV_CORE__ = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
