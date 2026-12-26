import test from "node:test";
import assert from "node:assert/strict";
import {createRequire} from "node:module";
const require=createRequire(import.meta.url);
const core=require("../extension/nav_core.js");
const pose={state:"tracking",lat:100,lng:100,confidence:.9};
const markers=[
{id:"near",name:"Near",categoryId:"chest",pos:[103,104],collected:false},
{id:"collected",categoryId:"chest",pos:[101,101],collected:true},
{id:"indoor",categoryId:"chest",pos:[100,101],indoor:true},
{id:"provisional",categoryId:"explore",pos:[101,100],provisional:true},
{id:"event",categoryId:"explore",pos:[100,120]},
{id:"bad",categoryId:"chest",pos:[null,100]},
{id:"other",categoryId:"gather",pos:[100,101]}];
test("nearest surface marker respects category and collected state",()=>{
 const result=core.nearestUncollected(markers,pose,"all");
 assert.deepEqual(result.map(x=>x.id),["near","event"]);
 assert.equal(result[0].distance,5);
 assert.equal(core.nearestUncollected(markers,pose,"explore")[0].id,"event");
 assert.deepEqual(core.nearestUncollected(markers,{...pose,state:"lost"},"all"),[]);
 assert.deepEqual(core.nearestUncollected(markers,{...pose,confidence:0},"all"),[]);
});
test("HUD preference validation clamps and ignores invalid values",()=>{
 assert.deepEqual(core.normalizeHudPrefs({x:10,y:-3,size:"large",opacity:5}),{x:1,y:0,size:"large",opacity:1});
 assert.deepEqual(core.normalizeHudPrefs({x:"bad",size:"wow",opacity:-1}),{x:null,y:null,size:"normal",opacity:.65});
 assert.deepEqual(core.hudPosition(1,1,375,667,260,160),{left:107,top:499});
});
