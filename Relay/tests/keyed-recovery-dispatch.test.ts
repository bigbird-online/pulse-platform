import {describe,it,expect} from 'vitest';
import {createKeyedRecoveryDispatch} from '../src/keyed-recovery-dispatch.js';

describe('native recovery per-key dispatch',()=>{
  it('coalesces the same key while another key advances and preserves failures for later retry',async()=>{
    let finishA!:()=>void,fail=true;const calls:string[]=[],errors:string[]=[];
    const dispatch=createKeyedRecoveryDispatch(async key=>{calls.push(key);if(key==='a')await new Promise<void>(resolve=>{finishA=resolve;});if(key==='b'&&fail)throw new Error('retained');},key=>{errors.push(key);});
    dispatch.start(['a','b']);await new Promise(resolve=>setImmediate(resolve));
    expect(calls).toEqual(['a','b']);expect(errors).toEqual(['b']);
    fail=false;dispatch.start(['a','b']);await new Promise(resolve=>setImmediate(resolve));
    expect(calls).toEqual(['a','b','b']);finishA();await new Promise(resolve=>setImmediate(resolve));
    dispatch.start(['a']);await new Promise(resolve=>setImmediate(resolve));expect(calls).toEqual(['a','b','b','a']);finishA();
  });
});
