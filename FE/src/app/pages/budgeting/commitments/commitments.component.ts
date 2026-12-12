import { Component, OnInit, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { AmountPipe } from '../../../shared/amount.pipe';
import { Router, RouterLink } from '@angular/router';
import { BudgetingService } from '../../../core/budgeting.service';
import { BudgetGroup, Commitment } from '../../../core/models';
import { ToastService } from '../../../core/toast.service';
import { CommitmentFormDialogComponent } from './commitment-form-dialog.component';

@Component({
  selector: 'app-commitments',
  standalone: true,
  imports: [CommonModule, RouterLink, AmountPipe, CommitmentFormDialogComponent],
  templateUrl: './commitments.component.html',
  styleUrl: './commitments.component.scss',
})
export class CommitmentsComponent implements OnInit {
  private api = inject(BudgetingService);
  private toast = inject(ToastService);
  private router = inject(Router);

  items = signal<Commitment[]>([]);
  /** Parent budget categories a commitment's payments can count in. */
  groups = signal<BudgetGroup[]>([]);
  loading = signal(true);
  /** Dialog: undefined closed, null add, a commitment edit. */
  dialog = signal<Commitment | null | undefined>(undefined);

  ngOnInit(): void {
    this.api.categories().subscribe({
      next: (c) => this.groups.set([...c.groups].sort((a, b) => a.order - b.order || a.name.localeCompare(b.name))),
      error: () => this.groups.set([]),
    });
    this.reload();
  }

  openAdd(): void {
    this.dialog.set(null);
  }

  edit(c: Commitment, event: Event): void {
    event.stopPropagation();
    this.dialog.set(c);
  }

  closeDialog(): void {
    this.dialog.set(undefined);
  }

  onSaved(id: string): void {
    const wasNew = this.dialog() === null;
    this.dialog.set(undefined);
    if (wasNew && id) {
      this.router.navigate(['/budgeting/commitments', id]);
    } else {
      this.reload();
    }
  }

  reload(): void {
    this.loading.set(true);
    this.api.commitments().subscribe({
      next: (rows) => {
        this.items.set(rows);
        this.loading.set(false);
      },
      error: (err) => {
        this.loading.set(false);
        this.toast.fromHttpError(err, 'Could not load commitments.');
      },
    });
  }

  open(c: Commitment): void {
    this.router.navigate(['/budgeting/commitments', c.id]);
  }

  remove(c: Commitment, event: Event): void {
    event.stopPropagation();
    if (!confirm(`Delete commitment “${c.name}” and its schedule?`)) return;
    this.api.deleteCommitment(c.id).subscribe({
      next: () => {
        this.toast.success('Commitment deleted.');
        this.reload();
      },
      error: (err) => this.toast.fromHttpError(err, 'Could not delete commitment.'),
    });
  }

  progressPct(c: Commitment): number {
    const total = c.payments_total || 0;
    if (!total) return 0;
    return Math.min(100, Math.round(((c.payments_completed || 0) / total) * 100));
  }
}
