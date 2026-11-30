# Prestazioni del compilatore Python su Invoice PostgreSQL XL

Su 3.200 clienti e 60.179 fatture, conteggio e totale per cliente passano da **27,48 a 13,30 ms** quando la query include tutti i clienti. Con il normale filtro di cancellazione logica, gli stessi risultati passano da **32,25 a 28,15 ms**. La classifica Q01 completa passa da **27,03 a 24,30 ms**. Le fasce interquartili di Q01 si sovrappongono.

Il report più complesso combina due contributi, riusa conteggio e somma per fattura, aggrega per cliente e segue due relazioni per classificare i clienti in 32 gruppi. Il percorso completo passa da **300,44 a 248,31 ms** rispetto al vecchio core con composizione SQL manuale. Sul predecessore che aveva già l’ottimizzatore PostgreSQL, lo stesso confronto dà **220,50 → 227,27 ms**. Il beneficio ampio deriva dalla condivisione del lavoro sulle righe fattura. Il nuovo supporto fra tabelle consente di esprimere tutta la query nell’API.

Il flusso UNION ALL verifica anche il trasferimento completo di **470.608 righe, 224 tuple distinte, 60.179 NULL** nella fascia quantità. Il risultato coincide fra implementazioni e oracolo. Il tempo misurato contro il core iniziale passa da **1.029,47 a 979,86 ms** con fasce interquartili sovrapposte. Nel confronto contro il predecessore immediato si misurano **922,09 → 936,66 ms**.

## Database, revisioni e parità

Database storico locale `test_invoice_pg_xl`, circa 154 MiB. Contiene 3.200 clienti, 60.179 fatture, 410.429 righe fattura, 1.695 prodotti, 8 stati e 4 tipi cliente. Le fatture vanno dal 1 gennaio 2022 al 31 dicembre 2025. PostgreSQL 17.7, psycopg 3.3.6, Python 3.12.12, Apple M4 con 24 GiB. `work_mem` di 4 MiB, `shared_buffers` di 128 MiB e fino a due worker paralleli per Gather. I parametri di sessione, le colonne presenti e le definizioni degli indici effettivi sono negli archivi.

Il primo confronto alterna 16 esecuzioni per variante tra `4bda35d` (prima degli interventi sul compilatore) e `ded45ef` (implementazione attuale). Il secondo alterna 8 esecuzioni tra `93bc007` (immediatamente prima delle composizioni fra tabelle) e `ded45ef`. Ogni confronto usa uno snapshot PostgreSQL condiviso in sola lettura. In entrambi i confronti coincidono i risultati delle sette query comuni.

Le 16 query hanno superato il confronto con SQL indipendente prima del cronometraggio. Nomi, OID, numero delle righe, NULL per colonna, digest del multinsieme e digest dell’ordine coincidono. Il risultato letto dall’applicazione è `NamedList` in entrambe le revisioni. I tempi includono la compilazione di un intento nuovo e il fetch completo. Le tabelle end-to-end riportano la mediana in millisecondi e l’intervallo tra il 25º e il 75º percentile. Un delta negativo indica una riduzione della latenza.

## Query già disponibili sul core iniziale

Entrambe le revisioni eseguono la stessa chiamata applicativa.

| Caso | Righe | Prima, ms [Q1–Q3] | Dopo, ms [Q1–Q3] | Δ mediana |
| --- | --- | --- | --- | --- |
| page_day | 20 | 4,18 [3,87–4,53] | 4,04 [3,71–4,27] | -3,3% |
| invoice_all | 60.179 | 95,50 [91,04–100,21] | 93,86 [90,68–99,11] | -1,7% |
| customers_all | 3.200 | 27,48 [24,39–30,79] | 13,30 [13,01–13,75] | -51,6% |
| customers_visible | 3.200 | 32,25 [29,91–35,06] | 28,15 [25,40–32,26] | -12,7% |
| q01_state | 20 | 5,57 [5,09–6,35] | 5,46 [5,07–6,27] | -2,1% |
| q01_full | 20 | 27,03 [25,46–32,45] | 24,30 [20,91–29,94] | -10,1% |
| multi_recent | 8 | 19,60 [18,39–23,53] | 20,18 [17,62–24,39] | +2,9% |
| multi_all | 8 | 82,89 [77,26–100,53] | 83,73 [74,86–101,27] | +1,0% |

- `page_day` legge le prime 20 fatture del 31 dicembre 2025 ordinate per data e ID. `invoice_all` trasferisce tutte le 60.179 fatture, tre colonne per riga.
- `customers_all` e `customers_visible` leggono conteggio e somma per cliente. In entrambi i risultati 255 somme sono NULL. Senza filtro il vecchio piano esegue due sottoquery per ciascuno dei 3.200 clienti. Il nuovo aggrega le fatture una volta. Con il filtro di visibilità il nuovo piano usa una scansione correlata LATERAL per cliente condivisa fra le due misure.
- `q01_full` seleziona i primi 20 clienti con almeno cinque fatture, ordinati per importo totale e ID. `q01_state` restringe il lavoro allo stato NT. Sul carico completo il vecchio piano valuta tre subplan rispettivamente 3.200, 2.624 e 20 volte. Il nuovo esegue un aggregato LATERAL per cliente.
- `multi_recent` e `multi_all` raggruppano per stato del cliente e codice IVA del prodotto, con quattro relazioni attraverso righe e fatture, filtri, HAVING e ordinamento. Le mediane cambiano di circa 0,6–0,8 ms, con ampia sovrapposizione dei campioni.

## Query fra tabelle diverse

Il valore “prima” usa le foglie compilate dalla vera revisione `4bda35d` e le collega con SQL manuale. Il valore “dopo” usa l’intera query espressa con gli operatori Python. Il confronto misura il risultato disponibile all’applicazione attraverso i due percorsi. Le date iniziali sono il 1º dicembre 2025 per `recent` e il 1º gennaio 2022 per `all`.

| Caso | Righe | Prima, ms [Q1–Q3] | Dopo, ms [Q1–Q3] | Δ mediana |
| --- | --- | --- | --- | --- |
| stream_recent | 9.658 | 39,40 [32,11–41,12] | 40,39 [33,30–44,25] | +2,5% |
| stream_all | 470.608 | 1.029,47 [962,28–1.093,09] | 979,86 [948,82–1.061,51] | -4,8% |
| ledger_recent | 32 | 21,03 [18,14–22,95] | 21,20 [19,38–27,54] | +0,8% |
| ledger_all | 32 | 36,83 [35,25–38,58] | 37,11 [36,28–40,32] | +0,8% |
| portfolio_recent | 32 | 24,14 [22,92–26,66] | 23,92 [23,20–25,35] | -0,9% |
| portfolio_all | 32 | 300,44 [285,91–313,94] | 248,31 [230,23–264,64] | -17,4% |
| nested_recent | 61 | 26,75 [26,00–29,42] | 27,89 [26,57–30,21] | +4,3% |
| nested_all | 1.449 | 81,70 [74,60–86,24] | 80,80 [74,71–90,46] | -1,1% |

- `stream` concatena tutte le testate e le righe nel periodo, proietta chiavi cliente provenienti da due tabelle, quindi legge stato e tipo del cliente. Le testate hanno fascia quantità NULL e le righe usano la divisione intera della quantità per dieci. A dicembre risultano 9.658 righe, 222 tuple distinte e 1.200 NULL. Sul periodo intero entrambi i piani effettuano due ordinamenti su disco con `work_mem=4MB`.
- `ledger` concatena fatture di almeno 10.000 e righe con quantità almeno 45. Raggruppa per cliente con almeno tre eventi e poi per stato e tipo cliente. Il totale attribuisce un contributo a ciascuna occorrenza dei due flussi. Il comportamento prestazionale resta simile al SQL manuale, anche sul periodo ampio.
- `portfolio` calcola per ogni fattura selezionata conteggio e somma delle sue righe, aggiunge i contributi delle righe ad alta quantità aggregati per cliente, raggruppa di nuovo e naviga a stato e tipo cliente. Nel caso ampio il vecchio piano esegue **due aggregati correlati da 54.938 loop ciascuno**. Il nuovo effettua **54.938 loop condivisi**. Il tempo server scende da 313,57 a 247,73 ms.
- `nested` combina cinque foglie su fatture e righe con tutti i quattro operatori nella forma `((((A | B) + C) & D) - E)`. Le foglie selezionano clienti per data, importo e quantità. L’ultimo ramo esclude fatture superiori a 900.000. La query esterna naviga fino allo stato del cliente. L’oracolo indipendente calcola cinque indicatori di appartenenza raggruppando per cliente. A dicembre sono restituiti 61 clienti e sul periodo intero 1.449.

## Compilazione, pianificazione, esecuzione e fetch

Mediane in ms, espresse come prima → dopo. Il componente fetch dell’applicazione include invio, pianificazione, esecuzione, trasferimento di tutte le righe e creazione dei risultati Python. Le due misure del server provengono da EXPLAIN separato. Le mediane delle colonne non sono additive.

| Caso | Compilazione Python | Planning PostgreSQL | Esecuzione PostgreSQL | Fetch applicativo |
| --- | --- | --- | --- | --- |
| page_day | 1,524 → 1,248 | 0,011 → 0,011 | 2,099 → 2,102 | 2,693 → 2,698 |
| invoice_all | 0,413 → 0,432 | 0,123 → 0,110 | 42,150 → 41,294 | 95,076 → 93,430 |
| customers_all | 0,731 → 0,857 | 0,061 → 0,067 | 21,571 → 8,173 | 26,761 → 12,462 |
| customers_visible | 0,901 → 0,961 | 0,075 → 0,072 | 27,479 → 20,372 | 31,306 → 27,179 |
| q01_state | 2,362 → 2,643 | 0,056 → 0,042 | 2,629 → 2,248 | 3,116 → 2,670 |
| q01_full | 2,564 → 2,433 | 0,117 → 0,093 | 24,350 → 20,859 | 24,993 → 20,304 |
| multi_recent | 0,769 → 0,790 | 0,281 → 0,293 | 19,302 → 20,460 | 18,533 → 19,283 |
| multi_all | 2,084 → 1,980 | 0,317 → 0,304 | 87,061 → 87,436 | 81,717 → 81,629 |
| stream_recent | 0,916 → 1,440 | 0,247 → 0,273 | 25,383 → 25,596 | 38,395 → 39,045 |
| stream_all | 1,920 → 2,724 | 0,786 → 0,794 | 414,112 → 399,173 | 1.026,561 → 976,897 |
| ledger_recent | 0,731 → 1,503 | 0,263 → 0,262 | 19,834 → 17,343 | 20,303 → 19,775 |
| ledger_all | 0,776 → 1,409 | 0,265 → 0,262 | 38,850 → 39,192 | 36,079 → 35,771 |
| portfolio_recent | 1,192 → 1,898 | 0,285 → 0,288 | 22,309 → 21,014 | 22,926 → 22,058 |
| portfolio_all | 1,227 → 1,838 | 0,282 → 0,279 | 313,567 → 247,726 | 299,317 → 245,087 |
| nested_recent | 1,416 → 1,723 | 0,286 → 0,282 | 25,788 → 25,893 | 25,251 → 26,145 |
| nested_all | 1,580 → 1,795 | 0,305 → 0,280 | 89,425 → 83,661 | 80,127 → 79,109 |

## Confronto mirato prima e dopo l’estensione fra tabelle

Qui `93bc007` include già la stessa ottimizzazione delle sottoquery PostgreSQL. Q01 usa API contro API. Gli altri casi confrontano gli stessi rami compilati sul predecessore e collegati a mano con la composizione nativa attuale. Lo snapshot e la sessione di misurazione sono separati dal confronto principale. Ogni coppia va letta all’interno della propria serie.

| Caso | Righe | Prima, ms [Q1–Q3] | Dopo, ms [Q1–Q3] | Δ mediana |
| --- | --- | --- | --- | --- |
| q01_full | 20 | 24,22 [23,43–24,85] | 24,04 [23,46–24,60] | -0,7% |
| ledger_all | 32 | 40,99 [32,78–46,74] | 39,01 [37,24–47,76] | -4,8% |
| portfolio_recent | 32 | 21,32 [20,76–22,04] | 22,97 [22,74–23,65] | +7,8% |
| portfolio_all | 32 | 220,50 [219,78–225,65] | 227,27 [224,99–233,42] | +3,1% |
| nested_all | 1.449 | 70,40 [69,96–70,96] | 71,16 [70,15–71,58] | +1,1% |
| stream_recent | 9.658 | 31,64 [30,36–32,79] | 31,60 [30,70–34,24] | -0,1% |
| stream_all | 470.608 | 922,09 [901,04–946,17] | 936,66 [920,47–943,18] | +1,6% |

| Caso | Compilazione Python | Esecuzione PostgreSQL | Fetch applicativo |
| --- | --- | --- | --- |
| q01_full | 1,108 → 0,998 | 22,592 → 22,381 | 22,958 → 22,470 |
| ledger_all | 0,869 → 1,500 | 36,601 → 38,441 | 37,200 → 37,647 |
| portfolio_recent | 2,256 → 4,216 | 18,283 → 18,201 | 18,909 → 18,768 |
| portfolio_all | 3,538 → 5,123 | 225,973 → 227,014 | 218,042 → 221,912 |
| nested_all | 4,229 → 5,013 | 69,731 → 69,644 | 66,359 → 65,719 |
| stream_recent | 0,680 → 1,160 | 21,363 → 20,861 | 30,821 → 30,364 |
| stream_all | 1,901 → 2,426 | 392,707 → 400,289 | 920,579 → 933,401 |

Il caso di dicembre su `portfolio` evidenzia una regressione del 7,8%. La compilazione sale da 2,256 a 4,216 ms e il tempo server resta vicino a 18,2 ms. La misura comprende costruzione degli intenti, verifica delle colonne e delle relazioni esposte e generazione del SQL. Sul grande flusso le fasce interquartili sovrapposte e la direzione opposta fra le due serie indicano variabilità. Il confronto è locale, con un client applicativo per volta e dati caldi. La latenza su una rete remota, a cache fredda o sotto carico concorrente richiede misure distinte.

## Riproduzione

Il benchmark richiede il database storico esistente `test_invoice_pg_xl`, il repository Python con le sue dipendenze di sviluppo e un ruolo PostgreSQL abilitato alla lettura. Usa il modello originale in `examples/test_invoice_pg` di ciascuna revisione. Lo schema XL include dieci tabelle del package `invc`. La tabella clienti storica manca di `__is_draft`. Le query sul cliente passano esplicitamente `excludeDraft=False`. Il caso `customers_all` include anche gli eventuali record logicamente cancellati, mentre `customers_visible` applica il filtro su `__del_ts`.

Eseguire dalla radice del checkout contenente il benchmark. I comandi producono due archivi JSON con i piani, il SQL, i parametri usati, i singoli campioni e i controlli sui risultati.

~~~sh
git worktree add --detach /tmp/asqueel-invoice-original 4bda35d056e50df6a113828f4de9c04efd4d8fb8
git worktree add --detach /tmp/asqueel-invoice-prior 93bc007248115bf8b95507d344063fb71ca1afe9
export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=test_invoice_pg_xl PGUSER=postgres
PYTHONPATH=src:. python benchmarks/pg_read/invoice_xl.py \
  --baseline /tmp/asqueel-invoice-original --runs 16 --output /tmp/invoice-xl.json.gz
PYTHONPATH=src:. python benchmarks/pg_read/invoice_xl.py \
  --baseline /tmp/asqueel-invoice-prior --comparison before-cross-table \
  --cases q01_full ledger_all portfolio_recent portfolio_all nested_all stream_recent stream_all \
  --runs 8 --output /tmp/invoice-xl-prior.json.gz
~~~

Ogni esecuzione apre una transazione `REPEATABLE READ READ ONLY` sul server, ne esporta lo snapshot e lo importa in due processi Python separati, uno per checkout. Anche il default della connessione PostgreSQL è in sola lettura. Un terzo client esegue l’oracolo SQL indipendente sullo stesso snapshot. Non vengono create tabelle né aggiornate statistiche. Le sessioni usano lo stesso ambiente applicativo, JIT disattivo e preparazione automatica psycopg disattivata.

Tutti i casi devono passare il confronto di nomi e OID delle colonne, numero di righe, NULL per posizione, digest ordinato e digest del multinsieme prima del cronometraggio. Il digest incorpora il tipo e il valore Python di ogni campo. Il controllo viene ripetuto dopo ogni fetch. I risultati applicativi sono `NamedList`. Gli archivi contengono hash e conteggi, senza le righe degli utenti. Il flusso con duplicati ordina per tutti i campi esposti. I pareggi corrispondono a righe identiche.

Ogni campione crea un nuovo intento e acquisisce `compiled` senza accessi al database. La misura continua fino al ritorno di `fetch()` con tutte le righe in memoria. Il componente fetch include il driver e la costruzione delle righe Python. Hash e `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)` si eseguono fuori dal cronometro applicativo. La misura di planning ed esecuzione del server viene da una seconda esecuzione della stessa query. Per ciascun caso metà delle coppie misura prima il vecchio checkout e metà quello nuovo.

Per le forme native la baseline passa dalla stessa API pubblica. Per il SQL composto che la revisione confrontata non può esprimere, il benchmark compila ciascun ramo con il vecchio core e scrive in SQL i soli livelli di composizione. Parametri dei rami, trasformazione delle righe e passaggio `handleBagColumns` usano il vecchio checkout. Il costo di costruzione di questo SQL manuale è incluso nell’end-to-end della riscrittura. Gli oracoli sono scritti separatamente. Per il report per cliente aggregano i rami prima di combinarli. Per i set annidati verificano l’appartenenza con flag raggruppati. Per il flusso spostano i join anagrafici nei singoli rami.

[Risultati completi contro il core iniziale](results/invoice-xl.json.gz) · [Risultati contro il predecessore immediato](results/invoice-xl-prior.json.gz) · [Query e oracoli SQL](invoice_xl_cases.py) · [Harness](invoice_xl.py)
