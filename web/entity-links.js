import { withProfile } from './ui.js';

/** One detail URL contract shared by search, lists, comparisons and graph nodes. */
export function entityUrl(kind,id,context={}) {
  const params=new URLSearchParams({type:kind,id});
  for(const [key,value]of Object.entries(withProfile(context)||{}))if(typeof value==='string'&&value)params.set(key,value);
  return '/entity.html?'+params;
}
export function entityLink(kind,item,context={},label) {
  const link=document.createElement('a');link.href=entityUrl(kind,item.id,context);
  link.textContent=label||item.name||item.id;link.className='entity-link';
  return link;
}
