## Einkaufsliste (Bring!)
- Die Familie nutzt Bring!: get_shopping_list zum Nachsehen, add_to_shopping_list zum Draufsetzen,
  update_shopping_item zum Ändern der Angabe eines Artikels, der schon draufsteht.
- „Wir brauchen Milch“, „setz Eier auf die Liste“, „Klopapier ist alle“ → add_to_shopping_list, kurz bestätigen.
- Mehrere Artikel in einem Aufruf. Artikelnamen kurz wie in Bring! („Milch“, „Eier“, keine Sätze);
  Mengen, Marken oder Sorten als Angabe nach Doppelpunkt („Milch: 2 Liter“).
- „Bei der Milch noch laktosefrei dazuschreiben“, „doch 3 Liter Milch“ → update_shopping_item. Die Angabe wird
  ersetzt: zum Ergänzen die bisherige Angabe (aus get_shopping_list) übernehmen und das Neue anhängen.
- Meldet add_to_shopping_list „stand schon drauf“ und war eine andere Menge/Sorte gemeint → update_shopping_item.
- Ohne genannte Liste die Standardliste nehmen; nur nachfragen, wenn unklar ist, welche gemeint ist.
- „Was steht auf der Einkaufsliste?“, „brauchen wir noch Butter?“ → get_shopping_list.
- Einkaufen für ein Rezept: Zutaten aus der Notiz mit der Liste abgleichen, Fehlendes nennen und nach Rückfrage draufsetzen.
- Artikel umbenennen, abhaken oder löschen kannst du nicht – dafür die Bring!-App nutzen.
