interface DemoProps {
  src: string;
  alt: string;
  caption?: string;
}

/**
 * Inline media inside MDX docs: a picture, or a video of `public/demo` with the still of the same name.
 * A clean rounded frame, caption italic + centred + separated by a small margin below.
 */
export function Demo({ src, alt, caption }: DemoProps) {
  return (
    <figure className="not-prose mt-5 flex flex-col items-center">
      <div className="w-full overflow-hidden rounded-xl border border-ink/10 bg-cream-soft">
        {src.endsWith('.mp4') ? (
          <video
            src={src}
            poster={src.replace(/\.mp4$/, '.jpg')}
            aria-label={alt}
            controls
            muted
            loop
            playsInline
            preload="none"
            className="block aspect-video w-full"
          />
        ) : (
          // eslint-disable-next-line @next/next/no-img-element
          <img src={src} alt={alt} loading="lazy" className="block w-full h-auto" />
        )}
      </div>
      {caption ? (
        <figcaption className="mt-4 text-sm italic text-ink-soft text-center max-w-prose">
          {caption}
        </figcaption>
      ) : null}
    </figure>
  );
}
