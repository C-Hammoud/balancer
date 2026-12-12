import { DestroyRef, WritableSignal, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { AbstractControl, FormGroup } from '@angular/forms';
import { merge } from 'rxjs';

/**
 * Commitment amounts (no interest):
 *   down payment = total amount (price) − principal
 *   balloon      = principal − installment × number of installments
 * The balloon is paid with the last installment; the down payment is its own schedule line.
 */

const FREQ_MONTHS: Record<string, number> = { monthly: 1, quarterly: 3, yearly: 12 };

/** Number of installments; mirrors payment_count() in BE/budgeting/commitment_schedule.py. */
export function paymentCount(termMonths: unknown, frequency: string | null | undefined): number {
  const step = FREQ_MONTHS[frequency || 'monthly'] ?? 1;
  const term = Math.max(Math.trunc(toNumber(termMonths)), 0);
  if (term <= 0) return 1;
  return Math.max(Math.ceil(term / step), 1);
}

export function toNumber(value: unknown): number {
  if (value === null || value === undefined || value === '') return 0;
  const n = typeof value === 'number' ? value : Number(String(value).replace(/,/g, ''));
  return Number.isFinite(n) ? n : 0;
}

export function round2(n: number): number {
  return Math.round((n + Number.EPSILON) * 100) / 100;
}

/** Total amount (price) − principal; 0 when no total is given or the principal covers it. */
export function autoDownPayment(total: unknown, principal: unknown): number {
  const t = toNumber(total);
  if (t <= 0) return 0;
  return round2(Math.max(t - toNumber(principal), 0));
}

/** Principal not covered by the regular installments; 0 when they cover it all. */
export function autoBalloon(principal: unknown, installment: unknown, count: number): number {
  return round2(Math.max(toNumber(principal) - toNumber(installment) * count, 0));
}

export interface CommitmentAmounts {
  total_amount: unknown;
  amount: unknown;
  down_payment: unknown;
  payment_amount: unknown;
  balloon: unknown;
  term_months: unknown;
  frequency: string | null | undefined;
}

export interface CommitmentSummary {
  count: number;
  downPayment: number;
  installment: number;
  balloon: number;
  /** Down payment + installments + balloon. */
  scheduledTotal: number;
  total: number;
  /** scheduledTotal − total (0 when no total is given). */
  difference: number;
  /** False when a total is given and the scheduled payments don't add up to it. */
  matches: boolean;
}

export function commitmentSummary(v: CommitmentAmounts): CommitmentSummary {
  const count = paymentCount(v.term_months, v.frequency);
  const downPayment = toNumber(v.down_payment);
  const installment = toNumber(v.payment_amount);
  const balloon = toNumber(v.balloon);
  const total = toNumber(v.total_amount);
  const scheduledTotal = round2(downPayment + installment * count + balloon);
  const difference = total > 0 ? round2(scheduledTotal - total) : 0;
  return {
    count,
    downPayment,
    installment,
    balloon,
    scheduledTotal,
    total,
    difference,
    matches: Math.abs(difference) < 0.005,
  };
}

/** Form value for an amount: '' for 0 is avoided so the field shows the calculated 0. */
export function amountText(n: number): string {
  return String(round2(n));
}

type AutoField = 'down_payment' | 'balloon';

/**
 * Keeps down_payment and balloon calculated while the inputs change, until the user types in
 * them ("manual"); reset() goes back to the calculated value. The form must have the controls
 * total_amount, amount, payment_amount, term_months, frequency, down_payment and balloon.
 */
export class CommitmentCalc {
  readonly manual = {
    down_payment: signal(false),
    balloon: signal(false),
  };
  readonly summary: WritableSignal<CommitmentSummary>;
  private readonly form: FormGroup;

  constructor(form: FormGroup, destroyRef: DestroyRef) {
    this.form = form;
    this.summary = signal(commitmentSummary(this.values()));
    const inputs = ['total_amount', 'amount', 'payment_amount', 'term_months', 'frequency'].map(
      (name) => this.ctrl(name).valueChanges
    );
    merge(...inputs)
      .pipe(takeUntilDestroyed(destroyRef))
      .subscribe(() => this.recalculate());
    // Typing in a calculated field keeps the typed value (calculated writes don't emit).
    for (const field of ['down_payment', 'balloon'] as AutoField[]) {
      this.ctrl(field)
        .valueChanges.pipe(takeUntilDestroyed(destroyRef))
        .subscribe(() => {
          this.manual[field].set(true);
          this.refreshSummary();
        });
    }
  }

  /**
   * After the form is filled (edit mode): a stored value that differs from the calculated one
   * was entered by hand, so it is kept until reset.
   */
  init(isNew: boolean): void {
    if (isNew) {
      this.manual.down_payment.set(false);
      this.manual.balloon.set(false);
      this.recalculate();
      return;
    }
    const auto = this.autoValues();
    this.manual.down_payment.set(round2(toNumber(this.ctrl('down_payment').value)) !== auto.down_payment);
    this.manual.balloon.set(round2(toNumber(this.ctrl('balloon').value)) !== auto.balloon);
    this.refreshSummary();
  }

  /** Back to the calculated value. */
  reset(field: AutoField): void {
    this.manual[field].set(false);
    this.recalculate();
  }

  autoValues(): Record<AutoField, number> {
    const v = this.form.getRawValue();
    return {
      down_payment: autoDownPayment(v.total_amount, v.amount),
      balloon: autoBalloon(v.amount, v.payment_amount, paymentCount(v.term_months, v.frequency)),
    };
  }

  private recalculate(): void {
    const auto = this.autoValues();
    for (const field of ['down_payment', 'balloon'] as AutoField[]) {
      if (!this.manual[field]()) {
        this.ctrl(field).setValue(amountText(auto[field]), { emitEvent: false });
      }
    }
    this.refreshSummary();
  }

  private refreshSummary(): void {
    this.summary.set(commitmentSummary(this.values()));
  }

  private values(): CommitmentAmounts {
    return this.form.getRawValue() as CommitmentAmounts;
  }

  private ctrl(name: string): AbstractControl {
    const c = this.form.get(name);
    if (!c) throw new Error(`CommitmentCalc: form has no "${name}" control`);
    return c;
  }
}
