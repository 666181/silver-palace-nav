(function (root) {
  "use strict";

  const MIN_TRAIL_STEP_PX = 8;
  const JUMP_SPLIT_PX = 200;
  const MAX_TRAIL_POINTS = 300;

  function nextReconnectDelayMs(attempt) {
    const step = Math.max(0, Number(attempt) || 0);
    return Math.min(8000, 1000 * Math.pow(2, Math.min(step, 4)));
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

  function nearestUncollected(markers, pose, filter = "all") {
    if (!Array.isArray(markers) || !pose || pose.state !== "tracking" ||
        !Number.isFinite(pose.lat) || !Number.isFinite(pose.lng) ||
        !Number.isFinite(pose.confidence) || pose.confidence < 0.42) return [];
    const seen = new Set();
    const results = [];
    for (const m of markers) {
      if (!m || typeof m.id !== "string" || !m.id || seen.has(m.id) ||
          m.collected || m.indoor || m.provisional || !["chest","explore"].includes(m.categoryId) ||
          (filter !== "all" && m.categoryId !== filter) || !Array.isArray(m.pos)) continue;
      const [lat,lng] = m.pos;
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) continue;
      seen.add(m.id);
      const dy = lat-pose.lat, dx = lng-pose.lng;
      results.push({id:m.id, name:String(m.name || m.title || m.itemId || m.id),
        region:String(m.region || ""), category:m.categoryId, lat,lng,
        distance:Math.hypot(dx,dy), bearing:(Math.atan2(dx,dy)*180/Math.PI+360)%360});
    }
    results.sort((a,b)=>a.distance-b.distance || a.id.localeCompare(b.id));
    return results.slice(0,5);
  }

  function normalizeHudPrefs(raw) {
    raw = raw && typeof raw === "object" ? raw : {};
    const clamp = (n,low,high)=>Math.min(high,Math.max(low,n));
    const x = Number.isFinite(raw.x) ? clamp(raw.x,0,1) : null;
    const y = Number.isFinite(raw.y) ? clamp(raw.y,0,1) : null;
    return {x,y:x===null||y===null?null:y,
      size:["small","normal","large"].includes(raw.size)?raw.size:"normal",
      opacity:Number.isFinite(raw.opacity)?clamp(raw.opacity,.65,1):1};
  }

  function hudPosition(x,y,w,h,hw,hh) {
    return {left:Math.round(8+Math.max(0,w-hw-16)*Math.min(1,Math.max(0,x))),
      top:Math.round(8+Math.max(0,h-hh-16)*Math.min(1,Math.max(0,y)))};
  }

  const exported = {
    nearestUncollected,
    normalizeHudPrefs,
    hudPosition,
    NavController,
    nextReconnectDelayMs,
    computeHudPlacement,
  };

  root.__SP_NAV_CORE__ = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
