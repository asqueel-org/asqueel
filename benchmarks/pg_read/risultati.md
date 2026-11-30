# Compilatore Python per PostgreSQL · risultati

Su 12.000 padri, la lettura completa degli aggregati passa da 73,884 a 24,674 ms (2,99×). Q01, che impone una soglia sul numero dei movimenti e ordina per fatturato prima del LIMIT 20, passa da 60,946 a 14,151 ms (4,31×). Su 32 padri i miglioramenti sono rispettivamente 1,11× e 1,27×. L’aggregato su un solo padre richiede 0,625 ms contro 0,547 ms iniziali. L’aumento proviene principalmente dalla compilazione di un intento nuovo.

La nuova API compone UNION ALL, un’aggregazione per padre, due join a partire dalla chiave esposta e una seconda aggregazione per reparto. Sul carico ampio impiega 23,941 ms inclusa la compilazione. L’oracolo PostgreSQL scritto a mano impiega 23,025 ms attraverso il solo driver. Il core iniziale non esprimeva questa query.

## Ambiente e metodo

Core iniziale `4bda35d056e50df6a113828f4de9c04efd4d8fb8`, core finale misurato `b9ab5b182814ce9e15432615626353dd56787502`. Il primo benchmark è stato acquisito prima delle modifiche. Lo stesso commit iniziale è stato poi eseguito da un checkout separato con il protocollo finale, che aggiunge la query semplice, i tipi e il cursore server. Le tabelle confrontano quest’ultima acquisizione con il finale. Nella prima acquisizione i tempi end-to-end su 12.000 padri erano 78,975 ms (aggregati) e 63,581 ms (Q01).

PostgreSQL 17.7, psycopg 3.3.6, Python 3.12.12, macOS ARM64 su Apple M4 con 24 GiB. Cluster di prova dedicato con socket Unix privato, un client, cache calda, `work_mem=4MB`, JIT disattivo e preparazione automatica psycopg disattiva. I tempi sono mediane di nove campioni dopo un riscaldamento. Nel confronto delle strategie si alterna l’ordine delle forme fisiche per sette campioni dopo il riscaldamento sullo stesso dataset.

La fixture deterministica genera 12.000 padri, 120.000 movimenti in due rami, 47 reparti, importi NULL e 480 padri senza figli. La variante sbilanciata usa 512 padri, 6.000 movimenti, un padre ad alta cardinalità e nessun indice sulla FK. Q01 riprende la forma dell’archivio storico verificato (SHA-256 `bcc4a6c41119b51d429e48315ec1096f3046f65ad95be4a8388e52abe4fcb00b`). I dati sono rigenerati.

## Query già esprimibili

Tempi in ms. La compilazione comprende la creazione dell’intento e il primo accesso a `compiled`. Il fetch completo crea un intento nuovo ed esegue `table.query(...).fetch()`. Planning ed esecuzione server provengono da un EXPLAIN ANALYZE distinto.

| Query e padri ammessi | Righe | Compilazione prima → dopo | Planning prima → dopo | Esecuzione prima → dopo | Fetch completo prima → dopo |
| --- | --- | --- | --- | --- | --- |
| simple-1 | 1 | 0,168 → 0,158 | 0,009 → 0,008 | 0,002 → 0,001 | 0,224 → 0,215 |
| simple-32 | 20 | 0,152 → 0,151 | 0,010 → 0,010 | 0,003 → 0,003 | 0,235 → 0,242 |
| simple-12000 | 20 | 0,147 → 0,147 | 0,010 → 0,010 | 0,006 → 0,006 | 0,233 → 0,237 |
| aggregates-1 | 1 | 0,443 → 0,506 | 0,020 → 0,026 | 0,012 → 0,010 | 0,547 → 0,625 |
| aggregates-32 | 32 | 0,441 → 0,496 | 0,021 → 0,025 | 0,180 → 0,053 | 0,764 → 0,685 |
| aggregates-12000 | 12000 | 0,698 → 0,722 | 0,068 → 0,084 | 64,092 → 14,342 | 73,884 → 24,674 |
| q01-1 | 1 | 0,546 → 0,562 | 0,030 → 0,029 | 0,019 → 0,012 | 0,694 → 0,689 |
| q01-32 | 20 | 0,561 → 0,561 | 0,031 → 0,029 | 0,243 → 0,055 | 0,952 → 0,748 |
| q01-12000 | 20 | 0,737 → 0,757 | 0,074 → 0,080 | 64,312 → 14,308 | 60,946 → 14,151 |

Il riuso di `compiled` richiede circa 0,0004–0,0005 ms. Il cursore server misura la latenza alla prima riga con un fetch di una riga. Il cursore client di psycopg riceve il risultato prima di restituire il controllo al codice Python. Il campo JSON `driver_first` comprende questo buffering. Il campo `driver_fetch` comprende tutte le tuple. Le ultime due colonne riportano la fascia interquartile del fetch pubblico.

| Caso | Prima riga cursore server prima → dopo | Driver completo prima → dopo | Fetch Q1–Q3 prima | Fetch Q1–Q3 dopo |
| --- | --- | --- | --- | --- |
| aggregates-1 | 0,123 → 0,138 | 0,078 → 0,088 | 0,539–0,575 | 0,614–0,654 |
| aggregates-32 | 0,131 → 0,173 | 0,247 → 0,128 | 0,743–0,798 | 0,663–0,696 |
| aggregates-12000 | 0,348 → 0,361 | 63,275 → 15,166 | 72,001–75,881 | 24,611–29,692 |
| q01-1 | 0,163 → 0,145 | 0,111 → 0,103 | 0,675–0,772 | 0,680–0,742 |
| q01-32 | 0,327 → 0,185 | 0,333 → 0,145 | 0,916–1,013 | 0,728–0,755 |
| q01-12000 | 60,917 → 13,264 | 61,071 → 13,405 | 60,772–61,229 | 14,094–14,227 |

## Query composta nuova

Il riferimento è SQL diretto. I tempi della nuova API e quelli dell’oracolo sono riportati separatamente.

| Padri | Righe | Compilazione API | Planning API | Server oracolo | Server API | Fetch SQL diretto | Fetch API |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 0,657 | 0,061 | 0,017 | 0,018 | 0,125 | 0,844 |
| 32 | 10 | 0,660 | 0,064 | 0,502 | 0,506 | 0,538 | 1,292 |
| 12000 | 10 | 0,893 | 0,130 | 25,847 | 26,133 | 23,025 | 23,941 |

## Strategie PostgreSQL

Le varianti producono le stesse righe ordinate e gli stessi OID. La forma raggruppata con filtro mantiene il predicato esterno e lo ripete sulla FK prima del GROUP BY quando la prova di equivalenza riesce. Il valore corrente di un parametro non partecipa alla scelta. Mediane server in ms.

| Fixture | Famiglia | Padri | Scalare | LATERAL | Raggruppata | Raggruppata con filtro disponibile | Default |
| --- | --- | --- | --- | --- | --- | --- | --- |
| indexed | aggregates | 1 | 0,014 | 0,018 | 11,021 | 0,013 | 0,009 |
| indexed | aggregates | 32 | 0,177 | 0,105 | 10,809 | 0,054 | 0,049 |
| indexed | aggregates | 12000 | 64,789 | 32,766 | 13,287 | 14,921 | 14,543 |
| indexed | q01 | 1 | 0,022 | 0,021 | 10,931 | 0,014 | 0,012 |
| indexed | q01 | 32 | 0,253 | 0,113 | 10,882 | 0,056 | 0,054 |
| indexed | q01 | 12000 | 63,755 | 32,641 | 13,203 | 14,741 | 14,546 |
| indexed | unfiltered | 12000 | 63,901 | 32,346 | 13,828 | 13,914 | 13,511 |
| indexed | parent_page | 1 | 0,014 | 0,017 | 10,987 | 0,014 | 0,010 |
| indexed | parent_page | 32 | 0,121 | 0,072 | 11,175 | 0,061 | 0,054 |
| indexed | parent_page | 12000 | 0,125 | 0,064 | 0,036 | 0,037 | 0,037 |
| skew_no_index | aggregates | 1 | 1,667 | 0,846 | 1,089 | 0,890 | 0,902 |
| skew_no_index | aggregates | 32 | 51,271 | 25,739 | 1,192 | 0,968 | 0,953 |
| skew_no_index | aggregates | 512 | 830,839 | 410,700 | 1,323 | 1,425 | 1,359 |
| skew_no_index | q01 | 1 | 2,675 | 0,938 | 1,141 | 0,947 | 0,940 |
| skew_no_index | q01 | 32 | 68,509 | 27,806 | 1,370 | 1,028 | 1,022 |
| skew_no_index | q01 | 512 | 725,864 | 444,552 | 1,436 | 1,495 | 1,438 |
| skew_no_index | unfiltered | 512 | 842,281 | 427,065 | 1,302 | 1,289 | 1,307 |
| skew_no_index | parent_page | 1 | 1,678 | 0,870 | 1,086 | 0,949 | 0,910 |
| skew_no_index | parent_page | 32 | 31,714 | 15,774 | 1,183 | 0,957 | 0,923 |
| skew_no_index | parent_page | 512 | 32,308 | 15,877 | 1,147 | 1,211 | 1,224 |

Per le letture ampie senza filtro il default raggruppa per FK. Per un intervallo su chiave intera accetta una congiunzione di confronti riconoscibili e copia la restrizione sulla stessa chiave del figlio. La regola si applica anche alla pagina ordinata per quella chiave crescente. Con un’uguaglianza sulla PK o una pagina ordinata sui soli padri in modo diverso mantiene LATERAL. Gli usi in EXISTS, i cast, le collezioni, i filtri opachi sui figli, le sottoquery con ordine o limite e quelle provenienti da callback conservano la sottoquery originaria.

Senza indice sulla FK, un predicato non riconosciuto può ancora comportare una scansione dei figli per padre. La compilazione non apre connessioni e non legge le statistiche del catalogo.

Nella query composta il confronto delle forme fisiche dà i tempi seguenti.

| Fixture | Padri | API | GROUP dopo UNION ALL | Parziali nei rami | Predicato dopo UNION ALL | Due colonne extra nei rami |
| --- | --- | --- | --- | --- | --- | --- |
| indexed | 1 | 0,017 | 0,016 | 0,020 | 0,016 | 0,017 |
| indexed | 32 | 0,503 | 0,511 | 0,517 | 0,502 | 0,518 |
| indexed | 12000 | 26,068 | 25,834 | 27,328 | 25,862 | 28,580 |
| skew_no_index | 1 | 1,898 | 1,885 | 1,840 | 1,891 | 2,070 |
| skew_no_index | 32 | 2,188 | 2,297 | 2,004 | 2,161 | 2,052 |
| skew_no_index | 512 | 2,522 | 2,557 | 2,554 | 2,620 | 2,686 |

I parziali nei rami richiedono più tempo sulla fixture ampia indicizzata. Il filtro sul campo di gruppo dopo UNION ALL impiega un tempo simile alla condizione esplicita nei due rami. Le due colonne extra aumentano il costo della forma ampia. Il compilatore conserva le proiezioni esplicite dei rami. In UNION, INTERSECT ed EXCEPT anticipare una proiezione può alterare la deduplica della riga intera.

L’esperimento `early_page` limita prima i padri ordinati per chiave. Su 12.000 padri indicizzati richiede 0,070 ms, contro 0,037 ms del default. Anticipare i primi padri cambia invece la risposta di Q01, che ordina per fatturato e impone una soglia sul conteggio.

## Verifiche e materiali

Gli hash delle righe ordinate, la cardinalità, i nomi e gli OID PostgreSQL coincidono tra baseline ripetuta e finale per tutti i dodici casi. Per la composta il riferimento iniziale è l’oracolo SQL. I test con valori letterali coprono figli assenti, importi NULL, correlazioni su chiavi diverse, EXISTS su aggregati, errori di cardinalità, OR e NOT, binding omonimi, ambiente dinamico, duplicati, proiezioni e conteggio su più livelli. I test PostgreSQL eseguono SQL reale. La suite del core per PostgreSQL e SQLite ha completato 5713 passed, 46 skipped, 17 xfailed. MySQL e SQL Server sono fuori dalla prova d’integrazione. Ruff passa. Mypy riporta i medesimi dieci errori già presenti alla revisione iniziale.

L’esperimento riguarda la latenza a caldo di un client locale. Throughput concorrente, avvio a cache fredda e traffico fra host richiedono misure distinte. Le differenze sui carichi minimi vanno lette insieme alla dispersione.

[Istruzioni di riproduzione](README.md) · [Baseline prima del codice](results/baseline.json.gz) · [Baseline ripetuta](results/baseline-replay.json.gz) · [Tempi, SQL, OID e piani finali](results/final.json.gz) · [Strategie alternate, campioni e piani](results/strategies.json.gz)
