'use strict';

class InputHold {
    constructor(delayMs, onSubmit) {
        this.delayMs = Math.max(0, Number(delayMs) || 0);
        this.onSubmit = typeof onSubmit === 'function' ? onSubmit : () => {};
        this._timer = null;
        this._text = null;
        this._seq = 0;
    }

    get hasPending() {
        return this._timer !== null;
    }

    get pendingText() {
        return this.hasPending ? this._text : null;
    }

    enqueue(text) {
        const t = String(text || '').trim();
        if (!t) return false;

        if (this._timer) {
            clearTimeout(this._timer);
            this._timer = null;
        }
        this._text = t;

        if (this.delayMs <= 0) {
            this._fire('immediate');
            return true;
        }

        const seq = ++this._seq;
        this._timer = setTimeout(() => {
            if (seq !== this._seq) return;
            this._fire('timer');
        }, this.delayMs);
        return true;
    }

    cancel(reason) {
        if (this._timer) {
            clearTimeout(this._timer);
            this._timer = null;
        }
        this._text = null;
        this._seq++;
        return reason || 'cancel';
    }

    flush(reason) {
        if (!this.hasPending) return false;
        if (this._timer) clearTimeout(this._timer);
        this._fire(reason || 'flush');
        return true;
    }

    _fire(reason) {
        this._timer = null;
        this._seq++;
        const t = this._text;
        this._text = null;
        if (!t) return;
        try {
            const r = this.onSubmit(t, reason);
            if (r && typeof r.catch === 'function') {
                r.catch((e) => console.error('[input-hold] submit failed:', e));
            }
        } catch (e) {
            console.error('[input-hold] submit threw:', e);
        }
    }
}

module.exports = { InputHold };