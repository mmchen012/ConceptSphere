# Dual Voice for NVDA #

Dual voice is an addon that made possible use of two different voices (currently both voices must support SAPI5 standard) for reading two languages one with Latin script and another with non-Latin writing script. For example, a user can select a voice for reading English as a language with the Latin writing script and select a voice for reading Persian (my language) as a language with the non-Latin writing script. 
Some of the languages with the Latin writing script are English, Czech, Croatian, Dutch, Finnish, French, German, Italian, Polish, Portuguese, Slovenian, Spanish, and Turkish.
On the other hand, some languages with the non-Latin script are Arabic, Belarusian, Bulgarian, Chinese, Greek, Hebrew, Japanese, Korean, Persian, Russian, and Ukrainian.

You can download the [latest version of the Dual Voice for NVDA from sourceforge](https://sourceforge.net/projects/dualvoice/files/latest/download) or download it from the [project homepage](https://mahmood-taghavi.github.io/dual_voice/).

Note 1: You can now use a custom dialog box entitled "Dual voice" in the NVDA menu to select the secondary voice and setting of the Dual voice.

Note 2: A complimentary free software namely SAPI_Unifier is designed to add support for Windows 10 oneCore voices and Microsoft speech platform (speech server) voices to the Dual Voice for NVDA. So, I suggest using [SAPI_Unifier](https://mahmood-taghavi.github.io/SAPI_Unifier/) to extend the capabilities of the Dual Voice.

Note 3: The latest version of NVDA which supports Windows XP and Windows Vista is NVDA 2017.3 and the latest Dual Voice which is compatible with that NVDA is version 3.1.


## Compatibility note for NVDA 2026.1 (64-bit) ##

Starting with NVDA 2026.1, NVDA is a 64-bit application and finally supports 64-bit SAPI 5 voices. Version 5.4 of this add-on is rebuilt for that release and requires NVDA 2026.1 or later.

This add-on switches between the primary and secondary voice inside a single in-process SAPI 5 voice using inline SAPI XML. A single in-process voice can only load voices of NVDA's own bitness, so on 64-bit NVDA both the primary and the secondary voice must be 64-bit SAPI 5 voices. A 32-bit SAPI 5 voice is not visible to the 64-bit NVDA process and therefore cannot be selected as the secondary voice here. Mixing a 64-bit voice with a 32-bit voice would require running the 32-bit voice in a separate 32-bit helper process and sequencing audio across two engines, which is outside what this single-engine design can do.

This package is distributed under the terms of the GNU General Public License, version 2. Please see the file "COPYING.txt" for further details.

Copyright © 2015-2022 Seyed Mahmood Taghavi-Shahri.
