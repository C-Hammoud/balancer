import {
  AfterViewInit,
  Component,
  DestroyRef,
  ElementRef,
  HostListener,
  OnInit,
  ViewChild,
  inject,
  input,
  output,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { DecimalPipe } from '@angular/common';
import { FormBuilder, ReactiveFormsModule, Validators } from '@angular/forms';
import { BudgetingService } from '../../../core/budgeting.service';
import { LocaleService } from '../../../core/locale.service';
import { ToastService } from '../../../core/toast.service';
import { BudgetGroup, Commitment } from '../../../core/models';
import { CommitmentCalc, toNumber } from './commitment-calc';

/** Fields whose change rebuilds the unpaid schedule lines on the server. */
const SCHEDULE_FIELDS = [
  'start_date',
  'term_months',
  'frequency',
  'payment_amount',
  'balloon',
  'down_payment',
  'down_payment_date',
] as const;
const AMOUNT_FIELDS = new Set(['amount', 'total_amount', 'down_payment', 'payment_amount', 'balloon']);

/**
 * Add or edit a commitment in a dialog. Down payment (total amount − principal) and balloon
 * (principal − installments) are calculated as you type, and stay editable.
 */
@Component({
  selector: 'app-commitment-form-dialog',
  standalone: true,
  imports: [ReactiveFormsModule, DecimalPipe],
  templateUrl: './commitment-form-dialog.component.html',
  styleUrl: './commitment-form-dialog.component.scss',
})
export class CommitmentFormDialogComponent implements OnInit, AfterViewInit {
  private api = inject(BudgetingService);
  private fb = inject(FormBuilder);
  private toast = inject(ToastService);
  private locale = inject(LocaleService);
  private destroyRef = inject(DestroyRef);

  /** null: add a new commitment; otherwise edit this one. */
  readonly commitment = input<Commitment | null>(null);
  readonly groups = input<BudgetGroup[]>([]);
  readonly saved = output<string>();
  readonly closed = output<void>();

  @ViewChild('firstField') private firstField?: ElementRef<HTMLInputElement>;

  readonly currencyOptions = this.locale.currencies;
  saving = signal(false);
  /** Edit mode: a change that rebuilds unpaid installments. */
  scheduleChanged = signal(false);

  form = this.fb.nonNullable.group({
    name: ['', Validators.required],
    total_amount: [''],
    amount: ['', [Validators.required, Validators.min(0)]],
    down_payment: ['0', Validators.min(0)],
    down_payment_date: [''],
    currency: [this.locale.defaultCurrency(), Validators.required],
    category_id: ['', Validators.required],
    start_date: [this.locale.todayIso(), Validators.required],
    term_months: [12, [Validators.required, Validators.min(1)]],
    frequency: ['monthly', Validators.required],
    payment_amount: ['', [Validators.required, Validators.min(0)]],
    balloon: ['0', Validators.min(0)],
    reminder_enabled: [true],
    reminder_days_before: [3, [Validators.required, Validators.min(0), Validators.max(90)]],
  });

  readonly calc = new CommitmentCalc(this.form, this.destroyRef);
  private original: Record<string, unknown> = {};

  get isEdit(): boolean {
    return !!this.commitment();
  }

  ngOnInit(): void {
    const c = this.commitment();
    if (c) {
      this.form.setValue({
        name: c.name || '',
        total_amount: numText(c.total_amount, ''),
        amount: numText(c.amount, ''),
        down_payment: numText(c.down_payment, '0'),
        down_payment_date: c.down_payment_date || '',
        currency: c.currency || 'USD',
        category_id: c.category_id || '',
        start_date: c.start_date || this.locale.todayIso(),
        term_months: c.term_months || 1,
        frequency: c.frequency || 'monthly',
        payment_amount: numText(c.payment_amount, ''),
        balloon: numText(c.balloon, '0'),
        reminder_enabled: c.reminder_enabled ?? true,
        reminder_days_before: c.reminder_days_before ?? 3,
      }, { emitEvent: false }); // keep the stored down payment / balloon for calc.init
      this.original = this.form.getRawValue();
    }
    this.calc.init(!c);
    this.form.valueChanges
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.scheduleChanged.set(this.isEdit && this.changedFields().some(isScheduleField)));
  }

  ngAfterViewInit(): void {
    queueMicrotask(() => this.firstField?.nativeElement.focus());
  }

  @HostListener('document:keydown.escape')
  onEscape(): void {
    this.close();
  }

  close(): void {
    if (!this.saving()) this.closed.emit();
  }

  resetAuto(field: 'down_payment' | 'balloon'): void {
    this.calc.reset(field);
    this.scheduleChanged.set(this.isEdit && this.changedFields().some(isScheduleField));
  }

  submit(): void {
    if (this.form.invalid) {
      this.form.markAllAsTouched();
      this.toast.error('Please fill in the required fields.');
      return;
    }
    const c = this.commitment();
    const payload = this.payload(c ? this.changedFields() : Object.keys(this.form.controls));
    if (c && !Object.keys(payload).length) {
      this.closed.emit();
      return;
    }
    this.saving.set(true);
    const req = c ? this.api.updateCommitment(c.id, payload) : this.api.createCommitment(payload);
    req.subscribe({
      next: (res) => {
        this.saving.set(false);
        this.toast.success(c ? 'Commitment updated.' : 'Commitment saved with payment schedule.');
        this.saved.emit(res.id || c?.id || '');
      },
      error: (err) => {
        this.saving.set(false);
        this.toast.fromHttpError(err, c ? 'Could not update commitment.' : 'Could not add commitment.');
      },
    });
  }

  /** Edit mode: controls whose value differs from the commitment as loaded. */
  private changedFields(): string[] {
    const now = this.form.getRawValue() as Record<string, unknown>;
    return Object.keys(now).filter((k) => {
      const a = this.original[k];
      const b = now[k];
      if (AMOUNT_FIELDS.has(k)) return toNumber(a) !== toNumber(b);
      if (k === 'term_months' || k === 'reminder_days_before') return Number(a) !== Number(b);
      return (a ?? '') !== (b ?? '');
    });
  }

  private payload(fields: string[]): Partial<Commitment> {
    const v = this.form.getRawValue() as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const f of fields) {
      let value = v[f];
      if (AMOUNT_FIELDS.has(f)) value = String(toNumber(value));
      if (f === 'term_months' || f === 'reminder_days_before') value = Number(value);
      if (f === 'down_payment_date') value = value || null;
      out[f] = value;
    }
    return out as Partial<Commitment>;
  }
}

function isScheduleField(f: string): boolean {
  return (SCHEDULE_FIELDS as readonly string[]).includes(f);
}

/** API decimal → input text ('1200.00' → '1200'); fallback when missing. */
function numText(value: string | number | null | undefined, fallback: string): string {
  if (value === null || value === undefined || value === '') return fallback;
  const n = Number(value);
  return Number.isFinite(n) ? String(n) : fallback;
}
