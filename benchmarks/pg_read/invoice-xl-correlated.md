# Sottoquery correlate su Invoice PostgreSQL XL

La somma per cliente delle medie delle sue fatture passa da **376,40 a 319,02 ms** sui 3.200 clienti (−15,2%) e da **53,74 a 47,07 ms** sui 407 clienti NT (−12,4%). Il nuovo compilatore accorpa somma e conteggio delle righe fattura. Per esistenza e top-1 le revisioni producono lo stesso SQL. Il top-1 su tutti i clienti richiede **95,73 → 95,78 ms**. Una riscrittura PostgreSQL misurata a parte, con due `LEFT JOIN LATERAL`, riduce il fetch integrale via driver da **83,13 a 40,36 ms**. Questa riscrittura è una candidata per il compilatore.

## Query e dati

Il database storico locale `test_invoice_pg_xl` occupava 161.402.003 byte con 3.200 clienti, 60.179 fatture e 410.429 righe fattura. Ogni query ordina il risultato per PK cliente. La variante NT filtra lo stato `NT`. La variante completa legge tutti i clienti visibili. Per entrambe valgono il filtro di cancellazione logica e `excludeDraft=False` del modello Invoice storico. Il filtro sulle fatture per le verifiche di esistenza è `date >= 2025-01-01`. Il filtro sulla riga qualificata è `quantity >= 48`.

| Famiglia | Risultato per cliente |
| --- | --- |
| EXISTS annidati | Esiste una fattura del periodo che contiene almeno una riga qualificata. |
| Negazioni | Tre colonne verificano se una fattura del periodo è priva di righe qualificate, se nessuna fattura del periodo ha righe qualificate e se tutte ne hanno. L’ultimo predicato è vero anche per l’insieme vuoto. |
| Top-1 | ID della fattura più recente fra tutte le date, ID e quantità della sua migliore riga qualificata. Fatture ordinate per data decrescente, righe per quantità decrescente, entrambe con NULL in fondo e PK decrescente come spareggio. |
| Top-1 con filtro | Stessi campi del top-1 per i clienti con almeno una fattura qualificata nel periodo e nessuna fattura del periodo priva di righe qualificate. |
| Somma delle medie | Su tutte le date, somma per cliente di `SUM(tot_price) / NULLIF(COUNT(*), 0)` calcolato sulle righe di ciascuna fattura. |

Le formule virtuali del benchmark vengono aggiunte al modello in memoria. Entrambe le revisioni usano le stesse `formulaColumn`, `#THIS.id`, `select`, `exists` e l’entry point `table.query(...).fetch()`. Il benchmark verifica nel testo SQL lo scope di ogni SELECT e le uguaglianze fra gli alias fisici dei due livelli. Ogni fattura confronta la propria FK con la PK del cliente esterno e ogni riga con la PK della fattura immediatamente esterna. Il controllo verifica anche posizione delle negazioni e ordinamento completo con limite uno. PostgreSQL può trasformare fisicamente la ricerca di esistenza. Sul carico completo il piano legge le tabelle fatture e righe in parallelo.

| Caso presente nel dataset | Tutti | NT |
| --- | ---: | ---: |
| Clienti | 3.200 | 407 |
| Nessuna fattura, su tutte le date | 255 | 30 |
| Nessuna fattura nel periodo | 508 | 59 |
| Fattura più recente esistente, ma senza riga qualificata | 2.080 | 266 |
| Pari data fra le fatture più recenti | 13 | 3 |
| Pari quantità fra le migliori righe qualificate della fattura scelta | 77 | 7 |
| Almeno una fattura del periodo con riga qualificata | 1.988 | 255 |
| Almeno una fattura del periodo senza riga qualificata | 2.547 | 327 |
| Almeno una fattura nel periodo e tutte con riga qualificata | 145 | 21 |

Nel top-1 completo l’ID fattura è NULL per 255 clienti e sia ID riga sia quantità sono NULL per 2.335 clienti. In NT i conteggi sono 30 e 296. Gli oracoli confrontano gli ID effettivamente scelti anche in presenza di parità. Tutte le fatture XL contengono almeno una riga fisica. Il caso fattura con zero righe fisiche rimane fuori dalla copertura del dataset. Il ramo con zero righe *qualificate* è esercitato.

## Prestazioni dalla creazione della query al fetch completo

Tempi in millisecondi, mediana [25º–75º percentile] su 16 esecuzioni per revisione. Δ misura la variazione della latenza mediana.

| Query | Righe | Prima | Dopo | Δ |
| --- | ---: | ---: | ---: | ---: |
| EXISTS annidati · NT | 407 | 18,56 [17,26–19,09] | 18,41 [16,79–19,68] | -0,8% |
| EXISTS annidati · tutti | 3200 | 19,07 [18,64–19,81] | 20,91 [19,06–21,24] | +9,7% |
| Negazioni · NT | 407 | 42,67 [42,10–43,98] | 43,56 [42,02–44,39] | +2,1% |
| Negazioni · tutti | 3200 | 49,07 [48,22–49,99] | 49,84 [47,36–50,06] | +1,6% |
| Top-1 · NT | 407 | 16,99 [16,62–17,93] | 16,79 [16,31–17,42] | -1,1% |
| Top-1 · tutti | 3200 | 95,73 [93,54–98,35] | 95,78 [94,82–97,55] | +0,1% |
| Top-1 con filtro · NT | 21 | 8,32 [7,92–8,86] | 8,44 [8,03–9,37] | +1,4% |
| Top-1 con filtro · tutti | 145 | 25,18 [23,70–25,91] | 23,45 [22,86–24,94] | -6,9% |
| Somma delle medie · NT | 407 | 53,74 [51,36–57,94] | 47,07 [44,46–48,96] | -12,4% |
| Somma delle medie · tutti | 3200 | 376,40 [364,92–398,36] | 319,02 [310,37–341,17] | -15,2% |

La maggiore variazione sfavorevole è sull’EXISTS completo (+9,7%). Il testo SQL e i binding coincidono per tutti gli otto casi di esistenza, negazioni e top-1. Nell’EXISTS completo cresce la mediana della fase fetch, mentre la mediana di esecuzione server scende da 14,80 a 14,39 ms. Per il top-1 con filtro completo la latenza complessiva scende del 6,9% con lo stesso SQL. Queste differenze descrivono le misure della sessione. Manca un cambiamento del piano generato che spieghi un guadagno o una regressione del compilatore per queste famiglie.

### Scomposizione delle mediane

In ogni cella i valori sono prima → dopo. La compilazione costruisce la query e richiede il suo SQL. Il fetch esegue la query già compilata fino alle ultime righe applicative `NamedList`. Planning ed esecuzione server provengono da un distinto `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`. Gli intervalli di ciascuna fase e i singoli campioni sono nell’archivio.

| Query | Compilazione Python | Planning PG | Esecuzione PG | Fetch applicativo |
| --- | ---: | ---: | ---: | ---: |
| EXISTS annidati · NT | 2,03 → 2,15 | 0,18 → 0,18 | 14,92 → 14,91 | 16,26 → 16,22 |
| EXISTS annidati · tutti | 0,84 → 0,82 | 0,16 → 0,18 | 14,80 → 14,39 | 18,19 → 19,70 |
| Negazioni · NT | 4,76 → 4,85 | 0,31 → 0,31 | 35,77 → 35,82 | 37,60 → 38,72 |
| Negazioni · tutti | 4,07 → 3,93 | 0,33 → 0,31 | 37,13 → 36,92 | 45,09 → 45,66 |
| Top-1 · NT | 4,67 → 4,41 | 0,10 → 0,10 | 10,79 → 10,91 | 12,61 → 12,37 |
| Top-1 · tutti | 4,52 → 4,67 | 0,11 → 0,12 | 82,76 → 82,73 | 90,93 → 91,49 |
| Top-1 con filtro · NT | 4,04 → 4,05 | 0,27 → 0,28 | 3,14 → 3,22 | 4,08 → 4,29 |
| Top-1 con filtro · tutti | 4,24 → 3,57 | 0,28 → 0,28 | 18,73 → 18,63 | 19,23 → 19,69 |
| Somma delle medie · NT | 2,23 → 1,95 | 0,09 → 0,10 | 55,58 → 45,07 | 51,34 → 45,60 |
| Somma delle medie · tutti | 2,90 → 2,47 | 0,10 → 0,10 | 391,09 → 315,74 | 373,17 → 317,88 |

Nel piano della somma delle medie, la baseline esegue due aggregazioni correlate sulle righe fattura, ognuna con 60.179 loop. Il compilatore attuale esegue un’unica aggregazione LATERAL con 60.179 loop che produce somma e conteggio insieme. Le mediane di esecuzione server sul dataset intero sono 391,09 → 315,74 ms.

## Forme PostgreSQL alternative per il top-1

Il piano scalare sceglie la fattura tre volte per ciascuno dei 3.200 clienti e la riga due volte per ciascuno dei 2.945 clienti con fattura. Una riscrittura seleziona la fattura una volta con `LEFT JOIN LATERAL` e, da quella fattura, seleziona ID e quantità della riga con un secondo `LEFT JOIN LATERAL`. Una terza forma usa `DISTINCT ON` per scegliere i vincitori globalmente, prima del join ai clienti. Nella query combinata calcola globalmente anche i booleani di esistenza.

I risultati sotto misurano il solo percorso SQL con psycopg e fetch integrale. Le tre forme sono ruotate per 12 ripetizioni per caso su uno snapshot in sola lettura. Prima delle misure sono stati confrontati nomi/OID, righe, NULL, ordine e multinsieme. I quattro digest coincidono anche con quelli del test applicativo.

| Query | Scalare corrente | Due LATERAL | DISTINCT ON |
| --- | ---: | ---: | ---: |
| Top-1 · NT | 11,82 [11,32–12,02] | 5,42 [4,98–5,98] | 41,06 [40,18–43,28] |
| Top-1 · tutti | 83,13 [82,42–84,35] | 40,36 [39,97–41,14] | 44,27 [43,33–45,09] |
| Top-1 con filtro · NT | 4,06 [3,62–4,30] | 2,83 [2,67–3,76] | 57,41 [56,47–57,51] |
| Top-1 con filtro · tutti | 18,42 [17,92–18,74] | 15,57 [15,32–16,66] | 59,37 [58,03–60,99] |

La condivisione del top-1 fattura/riga accorcia il fetch nei quattro casi provati. Il vantaggio maggiore si osserva quando si proiettano direttamente i vincitori su tutti i clienti o su NT. Con il filtro di esistenza il beneficio è minore. I risultati si riferiscono a questa distribuzione e a questi indici.

## Verifica e riproduzione

Confronto tra la baseline `4bda35d056e50df6a113828f4de9c04efd4d8fb8` e `1818b829b48f49c76681d742dcd8239e5428b83e`, che contiene lo stesso `src/` di `ded45ef`. Sulla revisione intermedia `93bc007` un controllo senza I/O ha prodotto identico SQL, parametri e albero delle correlazioni per tutti e dieci i casi rispetto alla revisione corrente. I tempi riportati confrontano la baseline iniziale e la revisione corrente.

PostgreSQL 17.7 su Apple Silicon, Python 3.12.12 e psycopg 3.3.6. I due interpreti hanno importato lo stesso snapshot esportato con `REPEATABLE READ READ ONLY`. La data di lavoro è fissata al 2025-12-31 e la lingua a en. JIT disattivato, work_mem 4 MB e preparazione automatica disabilitata. Dopo il riscaldamento, è stata alternata la precedenza vecchio/nuovo per ogni coppia. Il benchmark principale comprende 320 fetch applicativi temporizzati e la prova delle forme fisiche 144 fetch temporizzati tramite driver. I programmi leggono le tabelle esistenti. SQL sorgente e generato, binding, albero delle correlazioni, conteggi, digest, campioni e piani con buffer sono negli archivi.

L’oracolo SQL ricalcola l’esistenza con raggruppamenti e `bool_or`, i vincitori con `DISTINCT ON` e gli importi con aggregazioni per fattura e cliente. Il controllo prima delle misure richiede nomi delle colonne, OID PostgreSQL, quantità di righe, NULL per colonna e due digest SHA-256, uno ordinato e uno sul multinsieme. Ogni fetch misurato viene confrontato nuovamente con il digest atteso.

Dalla radice del worktree, con l’ambiente Python di sviluppo attivo e l’archivio storico Invoice XL già disponibile nel server locale:

~~~sh
git worktree add --detach /tmp/asqueel-xl-baseline 4bda35d
export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=test_invoice_pg_xl PGUSER=postgres
export PYTHONPATH=src:.
python benchmarks/pg_read/invoice_xl.py --baseline /tmp/asqueel-xl-baseline --suite correlated --runs 16 --output /tmp/correlated.json.gz
python benchmarks/pg_read/invoice_xl_top_plans.py --runs 12 --output /tmp/top-plans.json.gz
git worktree remove /tmp/asqueel-xl-baseline
~~~

[Formule e oracoli](invoice_xl_correlated.py) · [Runner applicativo](invoice_xl.py) · [Confronto tra forme SQL](invoice_xl_top_plans.py) · [Misure applicative](results/invoice-xl-correlated.json.gz) · [Misure delle tre forme PostgreSQL](results/invoice-xl-correlated-top.json.gz) · [Altri carichi su Invoice XL](invoice-xl.md)
