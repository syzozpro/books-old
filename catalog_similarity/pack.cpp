// Intern the normalized tokens once for all worker jobs. No raw text in the shared image.
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <unordered_map>
#include <vector>
#include <stdexcept>
#include "stores.hpp"
using namespace std;
using U=uint32_t;
static void readall(void* p,size_t n){ if(fread(p,1,n,stdin)!=n)throw runtime_error("missing bytes"); }
static string token(){
    U n;readall(&n,4);
    if(!n||n>16777216)throw runtime_error("invalid token");
    string s(n,' ');readall(s.data(),n);return s;
}
static void emit(const void* p,size_t n){if(fwrite(p,1,n,stdout)!=n)throw runtime_error("output failure");}
int main(){
    unordered_map<string,U> dict;
    StoreWeights unknown;
    unknown.fill(10.);
    vector<StoreWeights> freq{unknown};
    auto number=[&](const string& s){
        auto [it,added]=dict.try_emplace(s,dict.size()+1);
        if(added)freq.push_back(unknown);
        return it->second;
    };
    U n;readall(&n,4);
    for(U i=0;i<n;i++){
        U store;double weight;readall(&store,4);readall(&weight,8);
        if(store>=store_count)throw runtime_error("invalid store");
        U w=number(token());freq[w][store]=weight;
    }
    U last=0,count=0;
    vector<U> r(7);
    while(true){
        int c=fgetc(stdin);
        if(c==EOF){if(ferror(stdin))throw runtime_error("read failure");break;}
        ungetc(c,stdin);
        readall(r.data(),28);
        if(r[0]<=last||r[1]>=store_count||r[2]>1||r[6]>100)throw runtime_error("invalid row");
        last=r[0]; count++;
        size_t size=7ull+r[3]+r[4]+r[5]+r[6];
        if(size>100000)throw runtime_error("invalid size");
        r.resize(size);
        for(size_t i=7;i<size;i++)r[i]=number(token());
        emit(r.data(),size*4);
    }
    emit(freq.data(),freq.size()*sizeof(StoreWeights));
    U footer[]={count,U(freq.size())};
    emit(footer,8);
    if(fflush(stdout))return 1;
    fprintf(stderr,"Profiles %u, unique tokens %zu\n",count,dict.size());
}
