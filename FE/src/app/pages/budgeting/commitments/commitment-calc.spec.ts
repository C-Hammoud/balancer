import { DestroyRef } from '@angular/core';
import { FormBuilder } from '@angular/forms';
import {
  CommitmentCalc,
  autoBalloon,
  autoDownPayment,
  commitmentSummary,
  paymentCount,
} from './commitment-calc';

class FakeDestroyRef implements DestroyRef {
  private callbacks: (() => void)[] = [];
  onDestroy(cb: () => void): () => void {
    this.callbacks.push(cb);
    return () => undefined;
  }
  destroy(): void {
    this.callbacks.forEach((cb) => cb());
  }
}

function makeForm(values: Partial<Record<string, unknown>> = {}) {
  return new FormBuilder().nonNullable.group({
    total_amount: ['30000'],
    amount: ['25000'],
    payment_amount: ['600'],
    term_months: [36 as number | string],
    frequency: ['monthly'],
    down_payment: ['0'],
    balloon: ['0'],
    ...(values as object),
  });
}

describe('commitment-calc', () => {
  it('counts installments like the backend', () => {
    expect(paymentCount(36, 'monthly')).toBe(36);
    expect(paymentCount(12, 'quarterly')).toBe(4);
    expect(paymentCount(13, 'quarterly')).toBe(5);
    expect(paymentCount(24, 'yearly')).toBe(2);
    expect(paymentCount(0, 'monthly')).toBe(1);
    expect(paymentCount('', undefined)).toBe(1);
  });

  it('calculates the down payment from the total amount and principal', () => {
    expect(autoDownPayment('30000', '25000')).toBe(5000);
    expect(autoDownPayment('', '25000')).toBe(0);
    expect(autoDownPayment('20000', '25000')).toBe(0);
  });

  it('calculates the balloon from principal, installment and count', () => {
    expect(autoBalloon('25000', '600', 36)).toBe(3400);
    expect(autoBalloon('25000', '700', 36)).toBe(0);
    expect(autoBalloon('1000.10', '33.33', 30)).toBe(0.2);
  });

  it('summarises and flags a mismatch with the total', () => {
    const ok = commitmentSummary({
      total_amount: '30000', amount: '25000', down_payment: '5000', payment_amount: '600',
      balloon: '3400', term_months: 36, frequency: 'monthly',
    });
    expect(ok.scheduledTotal).toBe(30000);
    expect(ok.matches).toBeTrue();

    const off = commitmentSummary({
      total_amount: '30000', amount: '25000', down_payment: '6000', payment_amount: '600',
      balloon: '3400', term_months: 36, frequency: 'monthly',
    });
    expect(off.difference).toBe(1000);
    expect(off.matches).toBeFalse();

    const noTotal = commitmentSummary({
      total_amount: '', amount: '25000', down_payment: '0', payment_amount: '600',
      balloon: '3400', term_months: 36, frequency: 'monthly',
    });
    expect(noTotal.matches).toBeTrue();
  });

  describe('CommitmentCalc', () => {
    let destroy: FakeDestroyRef;
    beforeEach(() => (destroy = new FakeDestroyRef()));
    afterEach(() => destroy.destroy());

    it('fills calculated values for a new commitment and follows input changes', () => {
      const form = makeForm();
      const calc = new CommitmentCalc(form, destroy);
      calc.init(true);
      expect(form.controls.down_payment.value).toBe('5000');
      expect(form.controls.balloon.value).toBe('3400');
      expect(calc.summary().matches).toBeTrue();

      form.controls.payment_amount.setValue('650');
      expect(form.controls.balloon.value).toBe('1600');
      form.controls.amount.setValue('24000');
      expect(form.controls.down_payment.value).toBe('6000');
    });

    it('keeps a typed value until reset', () => {
      const form = makeForm();
      const calc = new CommitmentCalc(form, destroy);
      calc.init(true);

      form.controls.down_payment.setValue('6000');
      expect(calc.manual.down_payment()).toBeTrue();
      // 6000 + 36 × 600 + 3400 = 31000 ≠ 30000
      expect(calc.summary().difference).toBe(1000);
      form.controls.amount.setValue('24000');
      expect(form.controls.down_payment.value).toBe('6000');
      expect(form.controls.balloon.value).toBe('2400');
      expect(calc.summary().matches).toBeTrue();

      calc.reset('down_payment');
      expect(calc.manual.down_payment()).toBeFalse();
      expect(form.controls.down_payment.value).toBe('6000'); // 30000 − 24000
      form.controls.amount.setValue('25000');
      expect(form.controls.down_payment.value).toBe('5000');
    });

    it('treats stored values that differ from the calculation as manual in edit mode', () => {
      const form = makeForm({ down_payment: '7000', balloon: '3400' });
      const calc = new CommitmentCalc(form, destroy);
      calc.init(false);
      expect(calc.manual.down_payment()).toBeTrue();
      expect(calc.manual.balloon()).toBeFalse();
      expect(form.controls.down_payment.value).toBe('7000');
    });
  });
});
