# Moving from Genropy to Asqueel

## From a Genropy protocol number to numbering()

Use `table.options().numbering()` for an entity identifier, such as a
customer code, invoice number, delivery note or production batch.
Keep `table.options().counter('invoice_id')` for line positions within an
invoice. The two options are independent.

A Genropy invoice model might define this method:

```python
def counter_inv_number(self, record=None):
    return dict(code='A', format='$K$YY/$NNNNNN', period='YY',
                date_field='date', showOnLoad=True, recycle=True)
```

On PostgreSQL declare the same series in the Asqueel model:

```python
invoice.column('inv_number', size='10', unique=True)
invoice.column('date', dtype='D')
invoice.options().numbering(
    'inv_number', code='A', format='$K$YY/$NNNNNN',
    date_field='date', showOnLoad=True, recycle=True,
)
```

The first invoice dated in 2026 receives `A26/000001`. The first in 2027
receives `A27/000001`. A backdated invoice belongs to the year of its own
date. The application supplies the date.

### Define the series

Declare a physical, unencrypted text column of sufficient length. Include
a database unique constraint matching the scope of the series. In a
partitioned table this can require a composite unique index. Multiple
numbered fields on one table have independent progressives.

| Format | Reset | Example with code A |
| --- | --- | --- |
| `$K-$NNNN` | Never | A-0001 |
| `$K-$YYYY-$NNNN` | Yearly | A-2026-0001 |
| `$K-$YYYY$MM-$NNNN` | Monthly | A-202603-0001 |
| `$K-$YYYY$MM$DD-$NNNN` | Daily | A-20260310-0001 |

- `$K` expands to the fixed `code` (empty by default) or the value of
  `code_field`. Use one of those options. Include the series in the output
  or in the unique key when multiple series can have the same number.
- Use one final group of N characters preceded by a dollar sign. Its
  length sets the decimal width. Exhaustion raises an error. With
  `starting_value=100` the first automatic number is 101.
- `date_field` is required for periodic formats. Use a date column
  for calendar dates. `$YY` and `$YYYY` both imply a yearly boundary.
  Existing `parameters=dict(...)` declarations still work. A legacy
  `period` must agree with the format.
- `date_field` also controls chronological order unless
  `date_tolerant=True`. A separate `order_field` takes precedence and
  accepts a date or timestamp. To recycle released numbers, set
  `recycle=True` and supply an ordering field, explicitly or via the date.
  The lowest compatible gap wins. The two neighbouring dates are inclusive.
- For rules computed from the record, declare
  `invoice.options().numbering('inv_number', method='counter_inv_number')`.
  Implement that method on the application table. It must return a rule
  mapping for every record, including stored rows during realignment.
  Keep the mapping stable for a given series. An unrestricted field should
  have no active numbering declaration.

### Save and inspect

Use the ordinary table commands inside a transaction. The application
commits or rolls back. The following code assumes a table with a generated
primary key and no other mandatory fields.

```python
from datetime import date

table = db.table('invc.invoice')
row = dict(date=date(2026, 3, 10))
preview = table.guessCounter(record=row, field='inv_number')
table.insert(row)
number = row['inv_number']
db.commit()
```

A preview does not reserve anything. `showOnLoad` is a hint for the UI.
A supplied number must match the series, date, width, availability and
order. In particular, Asqueel rejects a free-form code such as `ROSSI`
even where a Genropy counter would have ignored it. To change series or
period on update, explicitly clear the number for reassignment or supply
a valid replacement in the same update.

Drafts wait for confirmation by default. Set `assignIfDraft=True` to
number drafts. A return to draft releases a recyclable number unless
`releaseOnDraft=False` or draft numbering is enabled. A logical deletion
keeps the number. Physical deletion releases it only with recycling.

Use `formatCounterSequence(field, record, number)` for formatting,
`lastCounterSequence(field, record)` for the series tail and
`freeCounterSequences(field, record, limit=500)` for gaps and their date
bounds. A record selects one series and period.

### Migrate existing data

1. Review the [migration plan](migrations.md). On PostgreSQL the first
   active rule adds `_asql_.counter` and `_asql_.counter_block`. The
   header locks the series by schema, table, field, code and physical
   partition. Each period has its own occupied and free ranges. Other
   adapters can read the model but reject numbered writes.
2. Pause writers. Check old formats, duplicate codes and dates. Resolve
   incompatible values before enabling the new writer. Migrate custom
   alphabets, cross-store rules and application callbacks separately.
3. For each series and period, call
   `table.realignCounterColumn('inv_number', record=row, floor=last_issued)`.
   For a non-recycling series, pass the highest historical number from
   Genropy, including any removed tail. For a recycling series normally
   omit the floor. Verify the last and next values before committing.
   Schema migration does not import Genropy counter tables.
4. Resume with one numbering engine. A period without blocks is initialized
   from the existing rows on first use. Direct SQL, bulk `sql_*` commands
   and database cascades bypass Python hooks. After such imports or
   repairs realign the affected periods before ordinary writes resume.
