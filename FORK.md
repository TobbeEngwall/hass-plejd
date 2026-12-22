# Plejd BLE 0.23.0 – installations- och testguide

Den här fristående forken bygger på [hass-plejd 0.22.4](https://github.com/thomasloven/hass-plejd/tree/v0.22.4) och [pyplejd 0.22.3](https://github.com/thomasloven/pyplejd/tree/49eddab19ac3015c424918ac4a2bf63ee21d66b6). Båda MIT-licenserna finns kvar. Biblioteket ligger nu i `custom_components/plejd/pyplejd`. Integrationen använder relativa importer. Uppdatera biblioteket manuellt vid framtida ändringar från originalprojektet.

## Prova lokalt först

1. Gör en backup i Home Assistant. Spara hela den nuvarande katalogen `/config/custom_components/plejd` utanför `custom_components`. Anteckna ett befintligt entity-ID och stäng Plejd-appen under testet.
2. Ersätt hela den gamla katalogen med **enbart** `custom_components/plejd` från arkivet, inklusive dess undermappar. Kontrollera att `/config/custom_components/plejd/manifest.json` och `/config/custom_components/plejd/pyplejd/__init__.py` finns. Du behöver ingen pip-installation på HAOS.
3. Starta om Home Assistant Core. Behåll den befintliga Plejd-konfigurationen. Integrationen använder samma domän, config entry och unika ID:n. Kör bara en kopia. Om originalet fortfarande hanteras av HACS kan nästa uppdatering skriva över den manuella installationen.
4. Kontrollera att lampan går att styra från dashboarden. Håll sedan in dimmerknappen och släpp. Testa även att Zigbee-lamporna fungerar som förut.
5. Vid problem, ersätt katalogen med den sparade originalkatalogen och starta om Core. Om HACS hanterar forken, byt även tillbaka nedladdningskälla. Ta inte bort kontot eller integrationens enheter.

## Lägg in repot i din fork

Utgå från din befintliga klon på datorn. Kontrollera med `git status` att du inte har egna osparade ändringar och med `git remote -v` att origin är din fork. Spara eventuellt eget arbete i den gamla submodulen separat. Kontrollera med `git ls-files --stage pyplejd` att sökvägen är en gitlink (160000).

Kör i repots rot **innan** du kopierar in arkivet.

```bash
git switch -c ble-watchdog
git rm --cached pyplejd
git rm .gitmodules
```

Om du redan tagit bort submodulen hoppar du över motsvarande git rm. Den gamla tomma mappen pyplejd i roten behövs inte. Om den innehåller en utcheckad submodul, flytta den utanför klonen. Kopiera sedan hela innehållet i den uppackade hass-plejd-mappen inklusive dolda filer till klonen. Behåll klonens egen .git-katalog.

```bash
git add -A
git diff --cached --stat
git ls-files custom_components/plejd/pyplejd
```

Kontrollera att bibliotekets Python-filer, LICENSE, tests och FORK.md finns med, att ingen gitlink återstår i roten och att inga privata filer följer med. När du är nöjd kan du publicera grenen.

```bash
git commit -m "Bundle pyplejd and recover stalled BLE sessions"
git push -u origin ble-watchdog
```

## HACS

Slå ihop grenen i din forks standardgren. Skapa en GitHub Release med taggen v0.23.0 från den uppdaterade grenen. Ingen separat release för pyplejd behövs.

I HACS, lägg till https://github.com/TobbeEngwall/hass-plejd som Custom repository av typen Integration. Välj den egna forken, kontrollera källans URL och versionen och starta om Core efter nedladdning. Om HACS blockerar samma domän, säkerhetskopiera först och ta bort originalets nedladdning i HACS innan du installerar forken. Behåll konfigurationen under Devices & services. En HACS-installation är inte verifierad mot live-tjänsten.

## Beteende och diagnostik

- En kontroll körs var 15:e sekund. Efter ett misslyckande väntar den tre sekunder och provar en gång till. Vid fortsatt fel med kvarvarande klient markeras enheterna otillgängliga och integrationen försöker skapa en ny session. Ett explicit BLE-avbrott utlöser återanslutning direkt. Utan tillgänglig gateway fortsätter kontrollerna periodiskt. Tiderna är intervall, inte en övre gräns för återanslutning.
- Anslutningsförsök har 30 sekunders tidsgräns, ping och skrivningar sex sekunder och stängning fem sekunder. En pågående kontroll kan fördröja nästa. Full statuspollning sker efter anslutning och därefter ungefär var tredje minut. Tidigare sessioners sena frånkopplingar ignoreras.
- Ett BLE-skrivfel stänger den felande sessionen och ljuskommandot rapporterar fel till HA. Inga gamla kommandon spelas upp på nytt. En automation kan avbrytas vid fel. Om övriga lampor ska fortsätta kan du använda `continue_on_error: true` på Plejd-steget i din automation.
- Vanliga dimrar slipper en extra färgtemperaturfråga. RSSI visar senaste annonserade mätvärde. Last seen avser annonsering, inte ett bevis på en aktiv anslutning.
- Hämta diagnostik för Plejd under Settings → Devices & services och sök efter `ble_health`. Där finns anslutningsstatus, senaste giltiga pongsvar, senaste inkommande BLE-notis (UTC), antal sessioner, återanslutningar, frånkopplingar, misslyckade kontroller och skrivfel sedan laddning. Granska personliga uppgifter före delning.
- Anslutningsstatus gäller hela meshens gateway. Om ping fungerar medan en enskild utgång ignorerar kommandon kan den fortfarande visas som tillgänglig. Ett svar på en BLE-skrivning bevisar inte att ljuset ändrats.

## Verifiera med din SPD-01

Koppla ur själva SPD-01 när den inte behövs. Kontrollera att entiteten går till unavailable. Koppla in uttaget igen och kontrollera att det går att styra utan Reload. Jämför ble_health före och efter och testa dimring från både dashboard och knapp. För felsökning, kör tillfälligt under Developer tools → Actions.

```yaml
action: logger.set_level
data:
  pyplejd.ble.connection: debug
  custom_components.plejd.plejd_site: debug
```

Läs Settings → System → Logs. Återställ loggnivåerna efteråt. Förväntade loggrader vid ett simulerat fel inkluderar Watchdog lost Plejd response eller BLE write failed.

## Automatiska tester

Kör från rotkatalogen i en separat Python 3.14-miljö (minst 3.14.2). Beroendena gäller utvecklingsmiljön.

```bash
python -m pip install -r tests/requirements.txt
python -m unittest discover -s tests -v
```

Testerna använder Home Assistant Core 2026.12.3, simulerad Bluetooth och inga riktiga Plejd-uppgifter. De testar inte fysisk radio, Plejds moln, HACS eller ett helt HAOS-system.
