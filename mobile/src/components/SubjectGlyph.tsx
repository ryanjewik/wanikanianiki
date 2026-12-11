/**
 * A subject's character -- or, for the radicals Unicode has no character for,
 * WaniKani's drawing of it.
 *
 * Those radicals ("beggar", "gun", "leaf", ...) come with `characters: null`
 * and an SVG instead, so a plain `<Text>{subject.characters}</Text>` leaves
 * the card blank. The SVG strokes with `var(--color-text, #000)` from a
 * `<style>` block: `SvgCss` reads the block, but not CSS variables, so the
 * variable is swapped for the colour the text would have been drawn in. That
 * keeps it white on a coloured card and ink on a plain one.
 */
import * as React from 'react';
import { StyleProp, StyleSheet, Text, TextStyle, View } from 'react-native';
import { SvgCss } from 'react-native-svg/css';

import type { Subject } from '@/data/types';

type Glyph = Pick<Subject, 'characters' | 'characterImageUrl'>;

/** One fetch per drawing for the life of the app; they are a few hundred bytes. */
const drawings = new Map<string, Promise<string | null>>();

function loadDrawing(url: string): Promise<string | null> {
  let pending = drawings.get(url);
  if (!pending) {
    pending = fetch(url)
      .then((response) => (response.ok ? response.text() : null))
      .catch(() => null);
    // A failure is not cached: offline now is not offline for good.
    pending.then((xml) => {
      if (xml === null) drawings.delete(url);
    });
    drawings.set(url, pending);
  }
  return pending;
}

/** The colour the drawing is stroked in, and any other variable's fallback. */
function recolour(xml: string, colour: string): string {
  return xml
    .replace(/var\(\s*--color-text\s*(,[^)]*)?\)/g, colour)
    .replace(/var\(\s*--[\w-]+\s*,\s*([^)]+)\)/g, '$1');
}

export function SubjectGlyph({
  subject,
  style,
}: {
  subject: Glyph;
  /** The text style the character would have had; the drawing takes its size and colour. */
  style?: StyleProp<TextStyle>;
}) {
  const url = subject.characters ? null : subject.characterImageUrl ?? null;
  const [xml, setXml] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (!url) return;
    let live = true;
    void loadDrawing(url).then((loaded) => {
      if (live) setXml(loaded);
    });
    return () => {
      live = false;
    };
  }, [url]);

  if (subject.characters) return <Text style={style}>{subject.characters}</Text>;

  const flat = StyleSheet.flatten(style) ?? {};
  const size = typeof flat.fontSize === 'number' ? flat.fontSize : 32;
  const colour = typeof flat.color === 'string' ? flat.color : '#000';
  // The box a line of this text takes, so swapping text for a drawing does
  // not shift the layout around it.
  const box = typeof flat.lineHeight === 'number' ? flat.lineHeight : size * 1.2;

  return (
    <View
      style={[
        styles.box,
        { width: size, height: box },
        flat.margin !== undefined && { margin: flat.margin },
        flat.marginBottom !== undefined && { marginBottom: flat.marginBottom },
        flat.marginTop !== undefined && { marginTop: flat.marginTop },
      ]}
    >
      {xml ? <SvgCss xml={recolour(xml, colour)} width={size} height={size} /> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  box: { alignItems: 'center', justifyContent: 'center' },
});
