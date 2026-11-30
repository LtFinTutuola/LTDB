# LTDB Edge Forwarder (Standalone x86 Windows & macOS)

Micro-agent leggero in Python 3.12 per l'acquisizione distribuita e la sincronizzazione bidirezionale dichiarativa (`full_state`) delle vendite tra il file Excel di cassa e LTDB.

---

## 1. Requisiti di Sistema
- **Sistema Operativo**: Windows (x86 / x64 con `pywin32` per scrittura live COM + fallback `openpyxl`) oppure macOS (`openpyxl`).
- **Python**: 3.12.
- **Dipendenze pip**:
  ```cmd
  pip install openpyxl pywin32
  ```

---

## 2. Sincronizzazione Dichiarativa (`full_state`) e Confini di Scrittura
- Il forwarder legge le righe valorizzate (`start_row..698`) e invia il delta verso `/api/v1/excel-synchronization/push-batch` riportando in `agent_status` l'`applied_state_hash` correntemente applicato su Excel.
- Quando lo stato su LTDB cambia (conferma cliente, applicazione sconto percentuale da WhatsApp, inserimento riga da UI `/vendite` o cleanup GDPR alla chiusura della finestra di 120s), LTDB risponde con `full_state`.
- **Confine rigoroso di scrittura:** il forwarder aggiorna **esclusivamente le colonne gestite** (`Col A`, `Col B..I`, `Col L`, `excel_code_column` default `N`, `excel_phone_column` default `O`, `excel_status_column` default `P`) e **mai oltre le righe valorizzate** elencate in `full_state.rows`, proteggendo eventuali righe digitate in contemporanea dal cassiere tramite pre-write guard.

---

## 3. Installazione e Avvio Automatico su Windows
1. Copiare la cartella `excel_agent\` sul PC di cassa (es. `C:\LTDB_Agent\`).
2. Verificare in `config.json` i parametri `ltdb_base_url`, `target_os` (`"windows"`) e `fallback_config.excel_file_path`.
3. Premere `Win + R` -> `shell:startup` e incollare un collegamento a `run_agent.bat` per l'esecuzione silenziosa (`pythonw.exe`).

---

## 4. Struttura dei File Locali e Retention
- `logs/agent_YYYY-MM-DD.log`: log operativi giornalieri (senza mai registrare numeri di telefono in chiaro).
- `state/hashes_YYYY-MM-DD.json`: cache giornaliera degli hash per riga, righe in `IDENTIFICATION_PENDING` e ultimo `applied_state_hash`.
- I file più vecchi di `retention_days` (default 30 giorni) vengono rimossi automaticamente.
