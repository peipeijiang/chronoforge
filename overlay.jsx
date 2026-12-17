import React from 'react';
import {Composition, OffthreadVideo, registerRoot, staticFile, useCurrentFrame, useVideoConfig, interpolate} from 'remotion';
import config from './config.json';

function Layer({item}) {
  const {fps, width} = useVideoConfig();
  const t = useCurrentFrame() / fps;
  if (t < item.start || t >= item.end) return null;
  const scale = item.pop ? interpolate(t - item.start, [0, .12, .19], [.7, 1.1, 1], {extrapolateRight:'clamp'}) : 1;
  return <div style={{
    position:'absolute', left:'8%', width:'84%', top:'65%', textAlign:'center',
    font:'bold ' + width * .056 + 'px sans-serif', color:'white',
    WebkitTextStroke: width * .006 + 'px black', paintOrder:'stroke fill',
    transform:'scale(' + scale + ')', ...item.style
  }}>{item.text}</div>;
}

function Film() {
  return <><OffthreadVideo src={staticFile('cut.mp4')} />
    {config.overlays.map((item, i) => <Layer item={item} key={i}/>)}</>;
}
registerRoot(() => <Composition id="Film" component={Film} width={config.width}
  height={config.height} durationInFrames={config.frames} fps={30}/>);
