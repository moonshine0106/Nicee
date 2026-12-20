import { useEffect, useState } from "react";
import "./studioWhale.css";

export function StudioWhale() {
  const ink = "light-dark(#26234c, #afaafb)";
  const coat = "light-dark(#302e63, #363469)";
  const pearl = "#fffefe";
  const shade = "#d9ddff";

  const [happy, setHappy] = useState(false);
  useEffect(() => {
    if (!happy) return;
    const timeout = window.setTimeout(() => setHappy(false), 1100);
    return () => window.clearTimeout(timeout);
  }, [happy]);

  return (
    <button type="button" className="studio-whale" aria-label="摸摸妮妮" data-happy={happy}
      onPointerEnter={event => { if (event.pointerType === "mouse") setHappy(true); }}
      onMouseDown={event => event.preventDefault()}
      onClick={() => setHappy(true)}
    >
      <svg viewBox="0 0 360 132" aria-hidden="true"
        fill="none" strokeLinecap="round" strokeLinejoin="round">
        {/* A crescent, a few stars and the trail of the jump. */}
        <g fill="currentColor">
          <path d="M61 28Q62 36 69 37Q62 38 61 46Q60 38 53 37Q60 36 61 28Z" />
          <path d="M234 18Q235 25 241 26Q235 27 234 34Q233 27 227 26Q233 25 234 18Z" />
          <path d="M306 86Q307 91 312 92Q307 93 306 99Q305 93 300 92Q305 91 306 86Z" />
          <path d="M280 9A10 10 0 1 0 288 25A9 9 0 0 1 280 9Z" />
          <circle cx="44" cy="66" r="2" />
          <circle cx="216" cy="39" r="1.5" />
          <circle cx="316" cy="43" r="1.6" />
        </g>
        <g stroke="currentColor" strokeWidth="1.6">
          <path opacity=".44" strokeDasharray="1 6" d="M20 109Q48 112 100 76M232 63Q299 18 327 39Q344 55 311 76" />
          <path opacity=".48" d="M38 87H66M72 87H77M55 94H90M64 112H108M116 112H131M96 119H149M253 101H285M277 108H314M235 116H266" />
          <path fill="currentColor" d="M97 98Q81 97 82 90Q86 85 97 98ZM104 105Q95 110 90 105Q89 101 104 105ZM271 95Q280 79 283 85Q286 90 271 95Z" />
          <circle cx="73" cy="71" r="2.2" />
          <circle cx="293" cy="81" r="1.7" />
        </g>

        <g className="nini-body">
          <g fill={coat} stroke={ink} strokeWidth="2.4">
            <path d="M133 87C128 100 111 107 110 100Q110 90 122 80Z" />
            {/* Overlap the tail root with the belly so the joint stays covered as it turns. */}
            <g className="nini-tail">
              <path d="M265 76C253 63 249 51 252 42Q253 38 258 41Q273 46 276 59
                Q289 45 308 49Q312 50 309 54Q299 71 279 73L267 79" />
              <path stroke="#9293ec" strokeWidth="2.6" d="M281 60Q290 52 301 52" />
            </g>
            <path d="M279 73C263 99 227 109 186 105C140 101 97 89 87 70Q85 66 86 62
              C88 33 126 10 174 27Q188 11 204 9Q211 8 208 15Q201 30 209 44
              C226 56 248 76 264 70" />
          </g>
          <path fill="#7977ce" d="M94 49C105 25 141 18 169 29C137 24 114 30 94 49ZM181 26Q193 14 205 12Q193 17 187 29Z" />
          <path fill={shade} d="M87 66L115 74Q194 99 226 85C239 91 260 85 279 73
            C263 99 227 109 186 105C140 101 97 89 87 70Z" />
          <path fill={pearl} d="M87.5 66Q98 73 109 68C131 66 147 82 181 86Q199 89 211 82
            Q223 73 238 79Q223 81 217 92C191 101 158 96 128 88Q99 81 87.5 66Z" />
          <path stroke={ink} strokeWidth="2.4" d="M279 73C263 99 227 109 186 105C140 101 97 89 87 70Q85 66 86 62" />
          <path fill={pearl} d="M138 54C135 45 155 33 168 38C178 44 149 59 140 56Q139 56 138 54Z" />
          <g className="nini-flipper">
            <path fill={coat} stroke={ink} strokeWidth="2.4"
              d="M161 80C165 95 190 124 206 118C215 113 198 88 174 81" />
            <path stroke="#9293ec" strokeWidth="2.6" d="M174 82Q190 85 201 100" />
          </g>

          {/* A glint in the eye, a smile and a pair of little stars on her back. */}
          <g className="nini-eye">
            <circle cx="119" cy="55" r="7.7" fill="#17152e" stroke={pearl} strokeWidth="1.6" />
            <circle cx="117" cy="52.4" r="2.7" fill={pearl} />
            <circle cx="122" cy="58" r="1.25" fill={pearl} />
          </g>
          <path className="nini-smile" d="M112 56Q119 46 126 56" stroke={pearl} strokeWidth="3" />
          <ellipse cx="132" cy="66" rx="7.2" ry="3.5" fill="#ffa7b4" transform="rotate(9 132 66)" />
          <path fill="#211f44" stroke="#211f44" strokeWidth="2" d="M87 65Q99 74 111 65Q110 84 94 69Z" />
          <path fill="#ffa7b4" d="M98 70Q102 69 108 71Q105 76 98 70Z" />
          <path stroke={pearl} strokeWidth="1.6" d="M193 46V55M188.5 50.5H197.5M208 60V65M205.5 62.5H210.5" />
          <g fill={pearl}>
            <circle cx="182" cy="42" r="1.3" />
            <circle cx="184" cy="58" r="1.5" />
            <circle cx="202" cy="55" r="1" />
          </g>
        </g>
        <path className="nini-heart" fill="#f77c97"
          d="M83 34C79 30 69 25 73 19Q77 14 83 20Q89 14 93 19C97 25 87 30 83 34Z" />
      </svg>
    </button>
  );
}
