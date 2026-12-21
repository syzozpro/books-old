// Lossless candidate compilation. Keep evidence that can qualify for aliases
// in ANY subset. The site's RelatedRank applies the final pool-dependent score.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <unordered_map>
#include <vector>
#include <unordered_set>
#include <span>
#include "stores.hpp"
using namespace std;
using U=uint32_t;
using Words=span<const U>;
struct Game{
    U id,store,guide;
    Words words,title,base,text;
    double discount;
};
struct Table{
    vector<U> raw;
    vector<Game> game;
    vector<StoreWeights> weights;
    vector<U> freq;
    explicit Table(const char *file){
        ifstream f(file,ios::binary|ios::ate);
        auto n=f.tellg();
        if(n<8||n%4)throw runtime_error("bad image");
        raw.resize(n/4);f.seekg(0);
        if(!f.read((char*)raw.data(),n))throw runtime_error("short image");
        size_t nw=raw.back(),count=raw[raw.size()-2];
        size_t dictionary=nw*sizeof(StoreWeights)/sizeof(U);
        if(!nw||dictionary+2>raw.size())throw runtime_error("bad dictionary");
        size_t end=raw.size()-2-dictionary;
        weights.resize(nw);freq.resize(nw);
        memcpy(weights.data(),raw.data()+end,nw*sizeof(StoreWeights));
        size_t p=0;
        while(p<end){
            if(end-p<7)throw runtime_error("bad record");
            const U *r=raw.data()+p;p+=7;
            auto take=[&](size_t k){
                if(k>end-p)throw runtime_error("short row");
                p+=k;return Words(raw.data()+p-k,k);
            };
            Game g{r[0],r[1],r[2],take(r[3]),take(r[4]),take(r[5]),take(r[6]),log(double(max(24u,r[6])))};
            if(g.store>=store_count||g.text.size()>100||(!game.empty()&&g.id<=game.back().id))throw runtime_error("invalid row");
            for(auto w:g.text)freq.at(w)++;
            game.push_back(g);
        }
        if(game.size()!=count)throw runtime_error("bad profile count");
    }
};
static uint64_t base_key(Words w){
    uint64_t h=0;
    for(U x:w)h=h*1000000007ULL+x;
    return h;
}
static U copy_min(U n){return max(8u,(3*n+3)/4);}
using List=vector<U>;
struct Index{
    const Table &t;
    unordered_map<uint64_t,List> bases;
    vector<List> titles,rare;
    // Only very common tokens can enter a high-coverage match with
    // fewer than two distinctive terms. No stop-word cutoff is used.
    struct Broad{ List all,prefix; };
    unordered_map<U,Broad> common[store_count];
    bool broad(U w,U store)const{return t.weights[w][store]<=log(100.)+1.000001;}
    U common_words(const Game& g,U store,U *out)const{
        U n=0;
        for(U w:g.text)if(broad(w,store))out[n++]=w;
        return n;
    }
    U prefix(U* v,U n,U size)const{
        U need=copy_min(size)-1;
        if(n<need)return 0;
        sort(v,v+n,[&](U a,U b){return t.freq[a]<t.freq[b]||(t.freq[a]==t.freq[b]&&a<b);});
        return n-need+1;
    }
    explicit Index(const Table& a):t(a),titles(a.freq.size()),rare(a.freq.size()){
        for(U i=0;i<t.game.size();i++){
            auto &g=t.game[i];
            if(g.guide)continue;
            if(!g.base.empty())bases[base_key(g.base)].push_back(i);
            for(U w:g.title)titles.at(w).push_back(i);
            if(g.text.size()<4)continue;
            for(U w:g.text)
                if(t.weights[w][g.store]-g.discount>=1/1.4-1e-6)rare[w].push_back(i);
            if(g.text.size()<8)continue;
            U v[100];U n=common_words(g,g.store,v);
            if(n<7)continue;
            U p=prefix(v,n,g.text.size());
            for(U j=0;j<n;j++){
                auto &post=common[g.store][v[j]];
                post.all.push_back(i);
                if(j<p)post.prefix.push_back(i);
            }
        }
    }
};
struct Query{
    const Index& x;
    const Table& t;
    vector<unsigned char> seen,term;
    List touched,hits;
    Query(const Index& i):x(i),t(i.t),seen(t.game.size()),term(t.weights.size()){}
    // Upper bound for every acceptance branch, including aliases. Exact
    // titles and strong base versions need no description evidence.
    bool possible(const Game& a,const Game& b,unsigned flags){
        U shared=0;
        if(flags&1)for(U w:b.title)shared+=!!(term[w]&4);
        double dice=shared?2.*shared/(a.title.size()+b.title.size()):0;
        if((flags&2)||(shared>=2&&dice>=.60))return true;
        U s=min(a.text.size(),b.text.size());
        if(s<4)return false;
        U k=0,d=0;
        double mass=0;
        for(U w:b.text){
            U m=term[w];
            if(!(m&3))continue;
            ++k;
            double v=clamp(t.weights[w][b.store]-b.discount,.1,5.)*((m&2)?1.4:1.);
            if(v>=.999999)++d;
            mass+=v;
        }
        if(k<4)return false;
        if(4*k>=3*s&&(d>=2||k>=8))return true;
        if(d<2)return false;
        if(shared>=2&&dice>=.50&&d>=3)return true;
        if(shared&&k>=7)return true;
        if(k<5||d<3)return false;
        if(shared&&dice>=.28&&mass>=8.999999)return true;
        if(k<7)return false;
        if(mass>=13.999999)return true;
        // Even a future alias cannot rescue a row rejected before finish().
        double bound=mass+7*dice+min(4.,k*.25);
        U cross=0;
        for(U w:b.words)if((term[w]&3)&&!(term[w]&8)){
            cross++;if(term[w]&2)bound+=2;
        }
        if(mass>=8.999999)for(U w:a.words)
            if(find(b.text.begin(),b.text.end(),w)!=b.text.end())cross++;
        if(cross>=2&&mass>=8.999999)bound+=min(6u,cross*2);
        return bound>=13.999999;
    }
    void visit(U id,U flag){
        auto &m=seen[id];
        if(!m)touched.push_back(id);
        m|=flag;
    }
    List run(U id){
        auto &g=t.game[id];
        touched.clear();hits.clear();
        for(U w:g.words)term[w]|=8;
        if(!g.base.empty()){
            auto it=x.bases.find(base_key(g.base));
            if(it!=x.bases.end())for(U i:it->second)visit(i,2);
        }
        for(U w:g.title){
            term[w]|=4;
            for(U i:x.titles[w])visit(i,(seen[i]&1)?17:1);
        }
        if(g.text.size()>=4){
            U j=0;
            for(U w:g.text){
                term[w]|=j++<18?2:1;
                for(U i:x.rare[w])visit(i,(seen[i]&4)?12:4);
            }
            // For a high-coverage pair with <2 distinctive words the
            // shorter row must share at least copy_min(shorter)-1 common
            // words. Its prefix must therefore intersect the longer row.
            if(g.text.size()>=8)for(U store=0;store<store_count;store++){
                U v[100],n=x.common_words(g,store,v);
                if(n<7)continue;
                U p=x.prefix(v,n,g.text.size());
                for(U j=0;j<n;j++){
                    auto it=x.common[store].find(v[j]);
                    if(it==x.common[store].end())continue;
                    for(U i:(j<p?it->second.all:it->second.prefix))visit(i,32);
                }
            }
        }
        for(U i:touched){
            unsigned m=seen[i];seen[i]=0;
            if(i!=id&&(m&58)&&possible(g,t.game[i],m))hits.push_back(t.game[i].id);
        }
        for(U w:g.words)term[w]=0;
        for(U w:g.text)term[w]=0;
        sort(hits.begin(),hits.end());
        return hits;
    }
};
int main(int argc,char **argv){
    if(argc!=4)return 1;
    Table t(argv[1]);Index x(t);
    U shard=stoul(argv[2]),parts=stoul(argv[3]);
    if(shard>=parts)return 2;
    List seeds;
    for(U i=0;i<t.game.size();i++)if(t.game[i].id%parts==shard)seeds.push_back(i);
    uint64_t total=0;
    #pragma omp parallel
    {
        Query q(x);
        #pragma omp for ordered schedule(dynamic,8)
        for(int j=0;j<(int)seeds.size();j++){
            U seed=seeds[j];List out=q.run(seed);
            U header[]={t.game[seed].id,U(out.size())};
            #pragma omp ordered
            {
                if(fwrite(header,4,2,stdout)!=2||(!out.empty()&&fwrite(out.data(),4,out.size(),stdout)!=out.size()))abort();
                total+=out.size();
                if((j+1)%2000==0)cerr<<j+1<<"/"<<seeds.size()<<" sources, "<<total<<" candidates\n";
            }
        }
    }
    cerr<<"Done "<<seeds.size()<<" sources, "<<total<<" candidates\n";
    return fflush(stdout)!=0;
}
