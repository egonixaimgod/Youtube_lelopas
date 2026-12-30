# YouTube Letöltő

Windows asztali alkalmazás YouTube (és sok más oldal) videóinak és zenéinek letöltéséhez.
A `yt-dlp`-t, az `ffmpeg`-et és a `deno`-t első indításkor magától letölti (kb. fél perc), semmit
nem kell külön telepíteni. A `yt-dlp`-t naponta frissíti, mert a YouTube gyakran változik.

## Funkciók

- **🎬 Videó** – az összes elérhető minőség táblázatban, a legjobb előre kijelölve: 8K, 4K, HDR,
  60 fps, „1080p Premium". A program pontosan azt a kép- és hangsávot menti el, amit a YouTube
  tárol, **újrakódolás nélkül**. A „Minden kodek" kapcsolóval a H.264, VP9 és AV1 külön választható.
- **🎵 Zene** – MP3 (128 / 192 / V0 / 256 / **320 kbps**) borítóképpel, vagy az **eredeti** Opus/AAC
  hangsáv érintetlenül. Az utóbbinál jobb hang nem létezik: a YouTube ~130 kbps Opust ad, e fölött
  a nagyobb MP3 bitráta már csak a fájlt hizlalja.
- **🥽 VR / 3D SBS** – a VR180 és 360°-os videókat magától felismeri, és a valódi, szemüvegbe való
  képet tölti le. A fájlnév végére a VR-lejátszók által ismert jelölés kerül (`_180_3D_SBS`,
  `_EAC360`, `_3D_SBS`). Ugyanez a videó a Videó módban lapos (2D) változatban is letölthető.
- **Fájltípus** – alapból a **Legjobb minőség**: a legjobb kép és a legjobb hang együtt, MP4-ben,
  indexképpel és kitöltött tulajdonságokkal. Kérhető MKV is, vagy AAC hangú MP4 régi TV-khez.
- **Hangsáv** – több nyelvű videónál az eredeti az alap, de bármelyik szinkron választható
- **🔴 Élő adás** – a **Leállítás** gombig vesz fel, és lejátszható fájlként menti el
- **Folytatás** – a megszakított letöltés onnan megy tovább, ahol abbamaradt
- **Ellenőrzés** – minden kész fájlt átvizsgál, és kiírja a valódi felbontást, kodeket és hosszt
- **✂️ Részlet letöltése csúszkával** – csak egy időintervallum, pl. egy 4 órás videóból a
  `3:00:00`–`3:20:00` rész. Nem a teljes videót tölti le és vágja ki: kiszámolja a szakaszhoz
  tartozó byte-tartományt, és párhuzamos Range kérésekkel tényleg csak azt szedi le.
  Egy 3,5 órás 4K videóból 30 másodperc kivágása ~64 MB letöltés, 7 másodperc.
- **Lejátszási lista** támogatás (részlet módban nem)
- **Önfrissítés** – induláskor megnézi, van-e újabb build a GitHubon, és felajánlja a
  telepítést. Egy kattintás: letölti, lecseréli magát és újraindul.
- **Naplózás** – minden művelet az exe melletti `zeneletolto.log` fájlba kerül

- **Lapok** – a fülsor végén lévő `+` gombbal új lapot nyithatsz (`Ctrl+T`), és egyszerre több
  letöltés futhat. Minden lap üresen indul, saját linkkel, minőséggel és naplóval.
  A lapfülön látszik, mit tölt épp és hol tart; ha elkészült, **zöld pipa** kerül rá –
  így másik lapról is látod, hogy kész van. Lap bezárása: a fülön az `✕` (`Ctrl+W`),
  váltás a fülre kattintva vagy `Ctrl+Tab`-bal.

## Használat

0. Ha több videót akarsz egyszerre, nyiss annyi lapot a `+` gombbal – a lépések
   laponként külön értendők.
1. Illeszd be a linket (**Beillesztés** gomb vagy Ctrl+V). A program magától elemzi:
   kiírja a címet, az előnézeti képet, a hosszt és az összes elérhető minőséget.
   Elemzés előtt a többi vezérlő szürke – nincs mit beállítani rajtuk.
2. Válassz módot (zene / videó / VR) és a listából minőséget.
3. Ha csak egy részlet kell, kapcsold be a **Csak egy részlet** kapcsolót, és húzd a csúszka
   két fogantyúját – vagy írd be az időpontokat a mezőkbe (`3:00:00`, `20:15`, `90`).
4. **↓ Letöltés**. A haladás sávon látszik a százalék, a sebesség és a hátralévő idő.

### Fájltípus és minőség

A YouTube a képet és a hangot **külön** tárolja (VP9/AV1/H.264 kép, Opus/AAC hang), ezért mindig
össze kell fűzni őket. Ez **újracsomagolás**, nem újrakódolás: a képsáv bitre ugyanaz marad.
A program soha nem kódol újra videót.

- **Legjobb minőség (MP4)**: a legjobb kép + a legjobb hang (Opus). Az Explorer indexképet és
  tulajdonságokat is mutat hozzá. Nézéshez VLC vagy MPC-HC ajánlott.
- **MP4 régi TV-hez (AAC)**: ugyanaz a kép + AAC hang, mert az Opust a régi eszközök nem ismerik.
- **MKV**: ugyanaz a kép + Opus hang, de a Windows nem mutat hozzá tulajdonságokat.

Részletnél az MP4 pontosan a kért időpontban kezdődik. Az MKV néhány másodperccel korábban, mert
minőségvesztés nélkül csak kulcsképkockánál lehet vágni, és az MKV ezt nem tudja elrejteni.

**Veszteségmentes forrás a YouTube-on nem létezik**: minden feltöltést tömörítve tárol. Ennél jobb
minőség viszont onnan nem szedhető le.

### A minőségekről

A YouTube minőségi címkéje nem mindig a pixelmagasság: egy 21:9-es ultrawide videó
3440×1440-es változata a YouTube-nál **2160p (4K)**. A program a YouTube saját címkéjét
használja, és mindig a `https` (DASH) streamet választja a HLS változat helyett – ugyanaz a
tartalom, de a HLS-nek hamisan magas a bitrátája, nincs byte-indexe, és lassabban is jön.

## Frissítés

A program induláskor összeveti a saját build számát a GitHubon közzétett legfrissebb
kiadással. Ha van újabb, felugrik egy ablak **Telepítés** és **Később** gombbal.
A Telepítés letölti az új exét, lecseréli a futót és újraindítja a programot.

A **„Ne jelenjen meg többé"** kapcsoló megjegyzett beállítás: mindkét gomb (Telepítés és
Később) elmenti. Ha kikapcsolod, újra kapsz értesítést.

Bekapcsolva többet nem ugrik fel magától – de bal alul megmarad egy zöld
`● Új verzió: build N` jelzés, amire kattintva bármikor előhozható ugyanez az ablak.

Kézzel bármikor kereshetsz frissítést a lábléc **Frissítés keresése** linkjével.

## Hibakeresés

Minden művelet naplózódik az exe melletti `zeneletolto.log` fájlba: a használt yt-dlp/ffmpeg
verzió, a kiadott parancsok, a letöltött byte-tartományok és a teljes hibaüzenetek.
A programból a **Naplófájl** gombbal éred el.

## Amit nem tud

Bejelentkezés nincs, ezért a korhatáros, privát és csak tagoknak szóló videók nem tölthetők le.

## Futtatás forrásból

```powershell
python zeneletolto.py
```

Csak a Python beépített moduljait használja, nincs `pip install`.

## Exe készítése

```powershell
.\build.bat                                        # csak build -> dist\YouTube Letolto.exe
.\rebuild_verzioszam_novelessel_es_github_pushal.bat   # build szám +1, build, GitHub push + release
```

A PyInstallert szükség esetén magától telepíti.

### Ikoncsere

Az ikon útvonala a `YouTubeLetolto.spec`-ben van, **név szerint** – a `build.bat`-ban nincs
ikonra hivatkozás. Ha lecseréled a `icon_youtube_letolto.ico` fájlt ugyanezzel a névvel,
a következő build már az újat használja, semmit nem kell átírni.

Valódi `.ico` kell, nem átnevezett PNG – a Tk ablakikon csak azt fogadja el. PNG-ből
bármelyik online vagy asztali ico-konverterrel készíthetsz ilyet.

A jelenlegi ikon egyetlen 512×512-es képet tartalmaz, és ez szándékos: a Windows a nagy
képből maga skáláz a tálcára, ami ennél a logónál élesebb, mint a fájlba előre beégetett
16/32 képpontos változatok.

### Betűtípus

A felület az [Inter](https://rsms.me/inter/) betűtípust használja (`betutipus/` mappa, SIL Open Font
License). A program csak saját magának tölti be, a Windowsba nem telepíti.
