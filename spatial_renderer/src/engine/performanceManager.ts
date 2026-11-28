import {AbstractEngine} from '@babylonjs/core';
import {ParticleMaterializer} from './particleMaterializer';
export class PerformanceManager {
 private low=0;private last=0;private level=0;private baselineBudget:number;
 constructor(private engine:AbstractEngine,private particles:ParticleMaterializer){this.baselineBudget=this.particles.budget;}
 // Level 0 = full quality, 1 = reduced particles + 1.5x scaling, 2 = no particles + 2x scaling.
 // Track the applied level so we only resize/refresh the particle budget when it actually changes.
 private apply(level:number){
  if(this.level===level)return;
  this.level=level;
  this.particles.budget=level===0?this.baselineBudget:level===1?30:0;
  this.engine.setHardwareScalingLevel(level===0?1:level===1?1.5:2);
 }
 tick(time:number){
  if(time-this.last<1000)return;
  this.last=time;
  const fps=this.engine.getFps();
  this.low=fps<30?this.low+1:Math.max(0,this.low-1);
  const target=this.low>=8?2:this.low>=3?1:0;
  // Degrade immediately on sustained low FPS; recover only after a clear margin to avoid thrashing.
  if(target>this.level)this.apply(target);
  else if(target<this.level&&this.low<=(this.level===2?5:1))this.apply(target);
 }
}
