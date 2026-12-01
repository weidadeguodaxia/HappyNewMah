// Receive complete snapshots independently of the text presented on screen.
export class ChatTextPlayback {
  private target = "";
  private shown = "";
  private frame: number | null = null;
  private previous: number | null = null;
  private budget = 0;
  private waiters: (() => void)[] = [];
  private readonly render: (text: string) => void;

  constructor(render: (text: string) => void) { this.render = render; }

  get displayed() { return this.shown; }

  seed(text: string) {
    if (!this.target && !this.shown) this.target = this.shown = text;
  }

  update(text: string, final = false) {
    // A replay, or the first chunk of a segmented final, can be shorter than
    // an already displayed snapshot. Do not run the display backwards.
    if (!final && this.target.startsWith(text)) return;
    this.target = text;
    if (!text.startsWith(this.shown)) {
      let common = 0;
      while (common < text.length && common < this.shown.length && text[common] === this.shown[common]) common++;
      if (common && /[\uD800-\uDBFF]/.test(text[common - 1])) common--;
      this.shown = text.slice(0, common);
      this.render(this.shown);
    }
    if (this.shown.length < this.target.length) this.schedule();
    else this.settle();
  }

  drain(): Promise<void> {
    if (this.shown === this.target) return Promise.resolve();
    return new Promise((resolve) => this.waiters.push(resolve));
  }

  cancel() {
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    this.settle();
  }

  private settle() {
    this.previous = null;
    this.budget = 0;
    for (const resolve of this.waiters.splice(0)) resolve();
  }

  private schedule() {
    if (this.frame === null) this.frame = requestAnimationFrame(this.tick);
  }

  private tick = (now: number) => {
    this.frame = null;
    const pending = this.target.length - this.shown.length;
    if (pending <= 0) { this.settle(); return; }
    const speed = pending < 24 ? 36 : pending < 100 ? 120 : pending < 400 ? 360 : pending < 1000 ? 900 : pending < 2500 ? 1500 : 2200;
    if (this.previous !== null) this.budget += speed * Math.max(0, now - this.previous) / 1000;
    this.previous = now;
    const count = Math.min(Math.floor(this.budget), pending, 72);
    let end = this.shown.length + count;
    // Never expose half of a UTF-16 surrogate pair, including emoji.
    if (end < this.target.length && end > this.shown.length && /[\uD800-\uDBFF]/.test(this.target[end - 1]) && /[\uDC00-\uDFFF]/.test(this.target[end])) end--;
    if (end > this.shown.length) {
      this.budget -= end - this.shown.length;
      this.shown = this.target.slice(0, end);
      this.render(this.shown);
    }
    if (this.shown.length < this.target.length) this.schedule();
    else this.settle();
  };
}
